"""
Agrolinking Commodity Intelligence — REST API v2.0
FastAPI application serving all intelligence data to the dev team.

EXISTING ENDPOINTS (v1):
  GET /                          Health check
  GET /summary                   Dashboard summary card data
  GET /commodities               All 17 live prices
  GET /forecasts/latest          Full forecast all commodities
  GET /forecasts/{commodity}     Single commodity full forecast
  GET /forecasts/{commodity}/{horizon}  Chart-ready weekly series
  GET /zonal/latest              All zonal and state prices
  GET /zonal/{commodity}         State prices + best sourcing
  GET /alerts/latest             WhatsApp-ready alert text

NEW ENDPOINTS (v2):
  GET /prices/kg                 All prices in NGN/kg + per unit
  GET /prices/kg/{commodity}     Single commodity NGN/kg
  GET /index/food                Food Price Index (base 2025=100)
  GET /index/volatility          Volatility Index per commodity
  GET /outlook/30d               30-Day outlook aggregate + per commodity
  GET /confidence                Model confidence scores
  GET /movers                    Biggest riser and faller today
  GET /alerts/early-warning      Latest real price vs its 3-month average (WFP alert thresholds)
  GET /shortage-surplus          Shortage/surplus scores per commodity per zone
  GET /seasonality/{commodity}   Monthly seasonality profile
  GET /spreads                   State price high/low spread per commodity
  GET /arbitrage                 Net arbitrage per kg after freight
  GET /arbitrage/{commodity}     Single commodity arbitrage detail
  GET /intelligence/latest       Full intelligence bundle (all metrics)
  GET /farm-prices               NGN/kg for AgLens farm crops (cassava, yam, groundnut, tomato,
                                 sweet potato, onion, pepper); ?state= picks the zone's price
  GET /farm-prices/{crop}        One farm crop: price, every zone, other varieties
  GET /export-prices             What buyers abroad pay: EU import prices, West African markets
  GET /export-prices/{commodity} One commodity abroad: history, each zone state's cost to get it there
  GET /docs                      Auto-generated Swagger UI
"""

import os
import re
import json
import glob
from datetime import datetime, timedelta
from typing import Optional
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

try:
    from slowapi import Limiter, _rate_limit_exceeded_handler
    from slowapi.errors import RateLimitExceeded
    from slowapi.middleware import SlowAPIMiddleware
    from slowapi.util import get_remote_address
    SLOWAPI_AVAILABLE = True
except ImportError:
    SLOWAPI_AVAILABLE = False

import db
from config.settings import COMMODITIES, DIRECTION_FLAT_PCT, FREIGHT_LABEL, FREIGHT_NGN_PER_KG_PER_100KM, HARVEST_MONTHS, LEAN_MONTHS
from pipeline.state_factors import load_factors, zone_defaults, factor_for, MEASURED
from pipeline.outlook import outlook as curve_outlook

# drift_models.PATTERN_SOURCE_WORDS (not imported: it pulls in the forecasting code)
PATTERN_WORDS = {"own": "its own real prices", "eu": "EU import prices from Nigeria (Eurostat)",
                 "calendar": "the crop calendar (estimated)"}

# ── Path configuration ─────────────────────────────────────────────────────
BASE_DIR       = os.path.dirname(os.path.abspath(__file__))
VALIDATED_DIR  = os.path.join(BASE_DIR, "outputs", "forecasts", "validated")
ZONAL_DIR      = os.path.join(BASE_DIR, "outputs", "forecasts", "zonal")
ALERTS_DIR     = os.path.join(BASE_DIR, "outputs", "daily_alerts")
INTEL_DIR      = os.path.join(BASE_DIR, "outputs", "intelligence")

# ── App setup ──────────────────────────────────────────────────────────────
app = FastAPI(
    title       = "Agrolinking Commodity Intelligence API",
    description = (
        "Nigerian agricultural commodity price forecasts, intelligence metrics, "
        "and zonal sourcing data across 18 commodities and 6 geopolitical zones. "
        "Data validated daily against Agricome Africa, WFP Nigeria, NGX, and live "
        "market sources. Base 2025=100 for index metrics."
    ),
    version     = "2.0.0",
    contact     = {
        "name":  "Agrolinking Research and Data Team",
        "url":   "https://agrolinking.com",
        "email": "data@agrolinking.com",
    },
)

CORS_ALLOWED_ORIGINS = [
    "https://pis.agrolinking.com",
    "https://agrolinking.com",
    "https://www.agrolinking.com",
]
# Local dev origins only added when explicitly enabled — never on
# the deployed VPS, which has no reason to set this.
if os.environ.get("ALLOW_LOCAL_DEV_CORS") == "1":
    CORS_ALLOWED_ORIGINS += [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
    ]

app.add_middleware(
    CORSMiddleware,
    # Restricted to real Agrolinking domains instead of "*" — closes the
    # last open item from docs/SECURITY.md's CORS section. If another
    # real frontend origin shows up (a staging URL, a new subdomain),
    # add it to CORS_ALLOWED_ORIGINS above rather than reopening this.
    allow_origins     = CORS_ALLOWED_ORIGINS,
    # allow_credentials=True with origins=["*"] is invalid per the CORS
    # spec (browsers reject the combination) — left False since the new
    # alerts auth uses an Authorization: Bearer header, not cookies, so
    # credentialed (cookie-carrying) cross-origin requests were never
    # needed here.
    allow_credentials = False,
    # Was GET-only, which meant browsers rejected the alerts endpoints'
    # POST (create) and DELETE (remove) requests via CORS preflight
    # before the request even reached auth — unrelated to whether the
    # caller was logged in, this blocked the feature outright.
    allow_methods     = ["GET", "POST", "DELETE"],
    allow_headers     = ["*"],
)

# ── Rate limiting ──────────────────────────────────────────────────────────
# Per-IP, in-memory (fine for the single VPS instance this runs on — would
# need a shared Redis backend if this ever scales to multiple instances
# behind a load balancer). 60/minute default covers a dashboard firing off
# its ~15-20 GET calls on page load with room for several refreshes, while
# still blocking scraping/abuse. /health is exempted so uptime monitors
# aren't throttled. The alerts write endpoints get a stricter explicit
# limit below since each call is a real Postgres write, not a cached read.
#
# Degrades gracefully: if slowapi isn't installed, the API still runs with
# no rate limiting rather than failing to start — same soft-dependency
# pattern as db.py for Postgres.
if SLOWAPI_AVAILABLE:
    limiter = Limiter(key_func=get_remote_address, default_limits=["60/minute"], headers_enabled=True)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(SlowAPIMiddleware)
else:
    limiter = None
    logger.warning("slowapi not installed — API running with no rate limiting")

def _exempt_from_rate_limit(func):
    """No-op if slowapi isn't installed, so routes can use this unconditionally."""
    return limiter.exempt(func) if limiter else func

def _strict_rate_limit(rate: str):
    """Overrides the default_limits above for one route. No-op without slowapi."""
    def decorator(func):
        return limiter.limit(rate)(func) if limiter else func
    return decorator

VALID_HORIZONS = ["daily", "weekly", "2_weeks", "monthly", "3_months", "6_months"]

# ── Helper functions ───────────────────────────────────────────────────────

def _reject_non_finite(token):
    raise ValueError(f"non-finite value {token}")

def _load_latest_valid_json(pattern: str, not_found: str):
    """
    Newest file matching pattern that parses cleanly with no NaN/Infinity.
    A pipeline run that produced NaN (e.g. corrupted input data) is skipped
    and the last good file is served instead — NaN can't be encoded as JSON
    and would otherwise turn every endpoint reading it into a 500.
    """
    files = sorted(glob.glob(pattern))
    if not files:
        raise HTTPException(status_code=404, detail=not_found)
    for path in reversed(files):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f, parse_constant=_reject_non_finite), os.path.basename(path)
        except (ValueError, OSError):
            continue
    raise HTTPException(status_code=503, detail="No valid data file available.")

def load_latest_validated():
    return _load_latest_valid_json(
        os.path.join(VALIDATED_DIR, "forecast_validated_*.json"),
        "No validated forecast files found.")

def load_latest_zonal():
    return _load_latest_valid_json(
        os.path.join(ZONAL_DIR, "zonal_forecast_*.json"),
        "No zonal forecast files found.")

def today_anchor(commodity_key: str):
    """
    (price, date) for "today", interpolated along the model's own daily
    curve the same way 07_zonal_forecast.py's national_anchor_price
    already is — reused here rather than recomputed, since that's the
    one place in the pipeline that already solves the problem this
    exists for: last_known_price/last_known_date only advance once a
    week (06_validate.py snaps its master.csv write to that week's
    Monday, matching the weekly granularity the rest of the pipeline
    uses), so a value that's supposed to look "live" each day the
    pipeline runs needs this instead of the raw last_known fields.
    Returns (None, None) on any failure — callers treat this as
    optional, not a reason to fail the whole response.
    """
    try:
        zonal, _ = load_latest_zonal()
        anchor = zonal.get("national_anchors", {}).get(commodity_key)
        if not anchor or not anchor.get("price"):
            return None, None
        return anchor["price"], zonal.get("run_date", "")[:10]
    except Exception:
        return None, None

def latest_real(key: str, data: dict):
    """
    The real price a forecast is built from (05_forecast last_real_*): price,
    per-unit price, date and source. last_known_price is that price carried
    forward to today by the chosen method when it is older, so a page
    can show "latest real price N450,000 (5 Oct, web price)" next to it.
    None for forecast files written before 17 Oct 2026.
    """
    price = data.get("last_real_price")
    if price is None:
        return None
    src = data.get("last_real_source")
    return {"price": price, "price_per_unit": price_per_kg(key, price)[0], "date": data.get("last_real_date"),
            "source": SOURCE_DISPLAY.get(src) or SOURCE_INFO.get(src, {}).get("name", src),
            "kind": SOURCE_CATEGORY.get(src, "other")}


# What the forecast line assumes, in plain words (pipeline/drift_models.py),
# for a label next to the chart. Most sloped lines are an inflation drift,
# not a call on that market, and a page should say so.
FORECAST_BASIS = {
    "naive": "Price holds at the latest real price",
    "infl": "Rises with food inflation",
    "trend": "Follows the recent price trend",
    "mix": "Half the recent price trend, half food inflation",
    "season": "Follows the usual seasonal pattern",
    "season+infl": "Usual seasonal pattern plus food inflation",
    # published from 14 Dec 2026 (pipeline/drift_models.py SHAPE_METHODS)
    "trend+season": "Recent price trend, then the usual seasonal rises and falls",
    "infl+season": "Rises with food inflation, with the usual seasonal rises and falls",
}


def forecast_outlook(data: dict):
    """Rising/falling phases, expected high and low of the published curve (pipeline/outlook.py)."""
    champ = data.get("champion") or {}
    src = champ.get("pattern_source")
    try:
        return curve_outlook(data, PATTERN_WORDS.get(src))
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def forecast_basis(data: dict):
    """Plain-words basis of the published line from its method ("short>long"), or None."""
    champ = data.get("champion") or {}
    if champ.get("mode") != "live" or not champ.get("method"):
        return None
    words = lambda m: FORECAST_BASIS.get(m) or FORECAST_BASIS.get(m.split("@")[0])
    short, _, long = champ["method"].partition(">")
    basis = words(short)
    if basis and long and words(long) and words(long) != basis:
        basis += f"; after 3 months, moving to: {words(long)[0].lower() + words(long)[1:]}"
    return basis


def load_latest_alert():
    files = sorted(glob.glob(os.path.join(ALERTS_DIR, "alert_validated_*.txt")))
    if not files:
        raise HTTPException(status_code=404, detail="No alert files found.")
    # Skip alerts rendered from NaN forecasts ("NnanK", "+nan%")
    for path in reversed(files):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if not re.search(r"(?<![a-z])nan(?![a-z])", text):
            return text, os.path.basename(path)
    raise HTTPException(status_code=503, detail="No valid alert file available.")

def load_latest_intelligence():
    return _load_latest_valid_json(
        os.path.join(INTEL_DIR, "intelligence_*.json"),
        "No intelligence data found. Run pipeline/08_intelligence.py first.")

def error_after_pct(vld: dict):
    """Post-correction validation error. 06_validate writes 'error_pct_after'."""
    return vld.get("error_pct_after", vld.get("error_after_pct"))

def normalise(name: str) -> str:
    return name.strip().lower()

def find_commodity(data: dict, name: str):
    target = normalise(name)
    for key in data:
        if normalise(key) == target:
            return key, data[key]
    return None, None

def price_per_kg(commodity: str, price_ngn_mt: float):
    """Convert NGN/MT to NGN/kg. Eggs return per crate."""
    if commodity == "Eggs":
        return price_ngn_mt, "NGN/crate"
    return round(price_ngn_mt / 1000, 2), "NGN/kg"

def run_date_from_file(fname: str) -> str:
    """Extract YYYY-MM-DD from a filename."""
    parts = fname.replace(".json","").replace(".txt","").split("_")
    for p in reversed(parts):
        if len(p) == 10 and p[4] == "-":
            return p
    return ""


# ══════════════════════════════════════════════════════════════════════════════
# V1 ENDPOINTS (existing, preserved)
# ══════════════════════════════════════════════════════════════════════════════

# HEAD too: uptime monitors (UptimeRobot's HTTP check) send HEAD, and a
# GET-only route answers 405, which they report as down (Nov 2026).
@app.api_route("/", methods=["GET", "HEAD"], tags=["Info"])
def root():
    """Health check and full API endpoint directory."""
    try:
        forecast, fname = load_latest_validated()
        last_updated = run_date_from_file(fname)
        n_commodities = len(forecast)
    except Exception:
        last_updated = "unknown"
        n_commodities = 0

    return {
        "status":        "operational",
        "api":           "Agrolinking Commodity Intelligence",
        "version":       "2.1.0",
        "commodities":   n_commodities,
        "last_updated":  last_updated,
        "docs":          "/docs",
        "v1_endpoints": [
            "GET /summary",
            "GET /commodities",
            "GET /forecasts/latest",
            "GET /forecasts/{commodity}",
            "GET /forecasts/{commodity}/{horizon}",
            "GET /zonal/latest",
            "GET /zonal/{commodity}",
            "GET /alerts/latest",
        ],
        "v2_endpoints": [
            "GET /prices/kg",
            "GET /prices/kg/{commodity}",
            "GET /index/food",
            "GET /index/volatility",
            "GET /outlook/30d",
            "GET /confidence",
            "GET /movers",
            "GET /alerts/early-warning",
            "GET /shortage-surplus",
            "GET /seasonality/{commodity}",
            "GET /spreads",
            "GET /arbitrage",
            "GET /arbitrage/{commodity}",
            "GET /intelligence/latest",
            "GET /supply",
            "GET /supply/{zone}",
            "GET /routes",
            "GET /routes/{origin}/{destination}",
        ],
        "v3_endpoints": [
            "GET /history/{commodity}",
            "GET /history/compare",
            "GET /history/fpi",
            "GET /alerts/saved",
            "POST /alerts/saved",
            "DELETE /alerts/saved/{alert_id}",
            "GET /alerts/check",
            "GET /meta",
            "GET /factors",
            "GET /factors?commodity={commodity}",
        ]
    }




@app.api_route("/health", methods=["GET", "HEAD"], tags=["Info"])
@_exempt_from_rate_limit
def health_check():
    """Dedicated health check endpoint for uptime monitoring services."""
    return {"status": "operational", "timestamp": datetime.now().isoformat()}

@app.get("/summary", tags=["Dashboard"])
def summary():
    """Dashboard hero card data — commodities tracked, accuracy, error, run date."""
    forecast, fname = load_latest_validated()
    run_date = run_date_from_file(fname)
    # Only count commodities that have real validation data
    validated_commodities = [
        d for d in forecast.values()
        if d.get("validation", {}) and
           (error_after_pct(d.get("validation", {})) is not None or
            d.get("validation", {}).get("within_target") is not None)
    ]
    within_target = sum(
        1 for d in validated_commodities
        if d.get("validation", {}).get("within_target", False)
    )
    errors = [
        error_after_pct(d.get("validation", {}))
        for d in validated_commodities
        if (error_after_pct(d.get("validation", {})) or 0) > 0
    ]
    total_validated = len(validated_commodities) if validated_commodities else len(forecast)
    avg_error = round(sum(errors) / len(errors), 2) if errors else 0

    # Pull top-level intelligence if available
    intel_summary = {}
    try:
        intel, _ = load_latest_intelligence()
        intel_summary = {
            "food_price_index":   intel.get("food_price_index", {}).get("value"),
            "volatility_index":   intel.get("volatility_index", {}).get("value"),
            "outlook_30d_pct":    intel.get("outlook_30d", {}).get("avg_pct_change"),
            "model_confidence":   intel.get("model_confidence", {}).get("avg_pct"),
            "alert_summary":      intel.get("early_warning_alerts", {}).get("summary"),
        }
    except Exception:
        pass

    # Measured forecast accuracy on real prices (13_select_forecaster.py),
    # not the post-correction validation gap above, which is ~100% by
    # construction (06_validate pulls each forecast toward the reference).
    acc = measured_accuracy()
    try:
        sources = [x["name"] for x in _real_data_summary()["sources"] if x["active"]]
    except Exception:
        sources = []

    # model_confidence is the 1-month accuracy under an older name; kept so
    # existing clients don't break, but it is the same number, not a second measure.
    if "model_confidence" in intel_summary:
        intel_summary["model_confidence"] = acc["mean_1_month_pct"]

    return {
        "commodities_tracked":    len(forecast),
        "verified_accuracy":      acc["at_95_label"],
        "verified_accuracy_pct":  acc["mean_1_month_pct"],
        "verified_accuracy_1_week":     acc["at_95_1_week_label"],
        "verified_accuracy_1_week_pct": acc["mean_1_week_pct"],
        "price_holds_1_month_pct": acc["price_holds_1_month_pct"],
        "price_holds_1_week_pct":  acc["price_holds_1_week_pct"],
        "commodities_measured":   acc["measured"],
        "avg_model_error_pct":    acc["mean_1_month_error_pct"],
        "last_pipeline_run":      run_date,
        "accuracy_target":        "1-week and 1-month forecast accuracy, tested on real prices as they arrive (goal 95%)",
        "validation_gap_pct":     avg_error,          # today's price vs reference after correction
        "data_sources":           sources,
        "zones":                  6,
        "states":                 12,
        "forecast_horizons":      VALID_HORIZONS,
        **intel_summary,
    }


@app.api_route("/commodities", methods=["GET", "HEAD"], tags=["Commodities"])
def list_commodities(
    include: Optional[str] = Query(None, description="farm_crops: also list the AgLens farm crops "
                                                     "(price only, no forecast; see /farm-prices)"),
):
    """
    All forecast commodities with live price, daily change, and validation status.
    With ?include=farm_crops the farm crops that have a current price are added
    after them, each with price_only true, its real price date, source and price
    type. Without it the list is unchanged (the dashboard reads it).
    """
    forecast, fname = load_latest_validated()
    zonal, _ = load_latest_zonal()
    national = zonal.get("national_anchors", {})
    run_date = run_date_from_file(fname)

    result = []
    for name, data in forecast.items():
        vld    = data.get("validation", {})
        daily  = data.get("horizons", {}).get("daily", {})
        detail = daily.get("forecast_end_detail", {})
        anchor = national.get(name, {})
        price  = anchor.get("price") or data.get("last_known_price", 0)
        per_kg, unit = price_per_kg(name, price)

        result.append({
            "commodity":          name,
            "price_ngn_mt":       price,
            "price_per_unit":     per_kg,
            "unit":               unit,
            "last_known_date":    data.get("last_known_date", ""),
            "day_change_pct":     anchor.get("day_change", 0),
            # "revision" = the change is a correction of our data, not a
            # market move (change_note says what); "new real price";
            # "forecast" = the forecast's own movement; null = no earlier update
            "day_change_kind":    anchor.get("change_kind"),
            "day_change_note":    anchor.get("change_note"),
            "pct_vs_reference":   anchor.get("pct_vs_ref", 0),
            "forecast_price":     detail.get("price", 0),
            "forecast_date":      detail.get("date", ""),
            "pct_change_daily":   detail.get("pct_change_from_today", 0),
            "validation_error":   error_after_pct(vld) or 0,
            "validation_status":  vld.get("status", "unknown"),
            "within_target":      vld.get("within_target", False),
            "currency":           "NGN",
        })
    if include == "farm_crops":
        result += farm_crops_as_commodities()
    return {
        "count":       len(result),
        "as_of":       run_date,
        "commodities": result,
    }


HORIZON_TO_DAYS = {"daily": 0, "weekly": 7, "2_weeks": 14, "monthly": 30, "3_months": 90, "6_months": 180}

def _load_forecasts_latest_from_postgres(horizon_filter=None):
    """
    Raises on any failure — caller falls back to the JSON path. Reads the
    single most recent national forecast run (one date shared across all
    commodities, matching the original one-file-per-day JSON behaviour)
    and reconstructs the exact same shape /forecasts/latest always
    returned, down to within_target = error_pct_after <= 3.0 (confirmed
    an exact identity by reading 06_validate.py's own computation, not
    an approximation) and pct_change/direction computed against
    last_known_price the same way 06_validate.py computes them.
    """
    days_wanted = [HORIZON_TO_DAYS[horizon_filter]] if horizon_filter else list(HORIZON_TO_DAYS.values())
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            WITH latest AS (
                SELECT max(f.time) AS t FROM forecasts f
                JOIN locations l ON l.location_id = f.location_id
                WHERE l.state = 'National'
            )
            SELECT c.name, f.horizon_days, f.predicted_price, f.forecast_date,
                   f.last_known_price, f.last_known_date, f.reference_price,
                   f.error_pct_before, f.error_pct, f.correction_applied, f.time,
                   f.national_anchor_price
            FROM forecasts f
            JOIN commodities c ON c.commodity_id = f.commodity_id
            JOIN locations l ON l.location_id = f.location_id, latest
            WHERE l.state = 'National' AND f.time = latest.t AND f.horizon_days = ANY(%s)
        """, (days_wanted,))
        rows = cur.fetchall()
    if not rows:
        raise RuntimeError("no national forecast rows found in Postgres")
    return rows


DAYS_TO_HORIZON = {v: k for k, v in HORIZON_TO_DAYS.items()}

def _pct_and_direction(price, last_known_price):
    if price is None or last_known_price is None or last_known_price <= 0:
        return 0, ""
    pct = round((price - last_known_price) / last_known_price * 100, 2)
    # a move under DIRECTION_FLAT_PCT is "flat", not "down" (audit 12 Dec 2026, P5)
    return pct, ("up" if pct >= DIRECTION_FLAT_PCT else "down" if pct <= -DIRECTION_FLAT_PCT else "flat")


@app.get("/forecasts/latest", tags=["Forecasts"])
def latest_forecast(
    horizon: Optional[str] = Query(None, description="Filter: daily|weekly|2_weeks|monthly|3_months|6_months")
):
    """Full validated forecast for all commodities. Optional horizon filter."""
    if horizon and horizon not in VALID_HORIZONS:
        raise HTTPException(status_code=400, detail=f"Invalid horizon. Valid: {VALID_HORIZONS}")

    if db.db_available():
        try:
            pg_rows = _load_forecasts_latest_from_postgres(horizon)
            run_date = ""
            by_commodity = {}
            for name, h_days, price, fdate, last_known, lk_date, ref_price, err_before, err_after, action, time, anchor_price in pg_rows:
                run_date = time.strftime("%Y-%m-%d")
                by_commodity.setdefault(name, {})[h_days] = {
                    "price": float(price), "date": fdate.strftime("%Y-%m-%d") if fdate else "",
                    "last_known": float(last_known) if last_known is not None else None,
                    "last_known_date": lk_date.strftime("%Y-%m-%d") if lk_date else "",
                    "ref_price": float(ref_price) if ref_price is not None else 0,
                    # No reference = 06_validate found no recent real price
                    # ("unchecked"): within_target is None, not err 0 <= 3.
                    "checked": ref_price is not None,
                    "err_before": float(err_before) if err_before is not None else 0,
                    "err_after": float(err_after) if err_after is not None else 0,
                    "action": action or "",
                    "anchor_price": float(anchor_price) if anchor_price is not None else None,
                }
            result = {}
            for name, by_horizon in by_commodity.items():
                if horizon:
                    h = by_horizon.get(HORIZON_TO_DAYS[horizon])
                    if not h:
                        continue
                    pct, direction = _pct_and_direction(h["price"], h["last_known"])
                    err_after = h["err_after"]
                    result[name] = {
                        "horizon": horizon, "forecast_date": h["date"],
                        "forecast_price_ngn": h["price"], "pct_change": pct, "direction": direction,
                        "validation_error": err_after,
                        "within_target": err_after <= 3.0 if h["checked"] else None,
                    }
                else:
                    horizon_summary = {}
                    for h_days, h in by_horizon.items():
                        h_name = DAYS_TO_HORIZON.get(h_days)
                        if not h_name:
                            continue
                        pct, direction = _pct_and_direction(h["price"], h["last_known"])
                        horizon_summary[h_name] = {
                            "date": h["date"], "price": h["price"], "pct_change": pct, "direction": direction,
                        }
                    any_h = next(iter(by_horizon.values()))
                    # national_anchor_price only lives on the horizon_days=0
                    # row (that's the one 07_zonal_forecast.py's national
                    # write attaches to) — any_h could be any horizon, so
                    # look it up by h_days=0 specifically, not any_h.
                    daily_h = by_horizon.get(0)
                    result[name] = {
                        "last_known_price": any_h["last_known"] or 0,
                        "last_known_date": any_h["last_known_date"],
                        # Interpolated daily — see today_anchor() for why
                        # last_known_date above only moves weekly.
                        "today_price": daily_h["anchor_price"] if daily_h else None,
                        "today_date": run_date,
                        "validation": {
                            "reference_price": any_h["ref_price"], "error_before_pct": any_h["err_before"],
                            "error_after_pct": any_h["err_after"], "action": any_h["action"],
                            "within_target": any_h["err_after"] <= 3.0 if any_h["checked"] else None,
                            "status": "validated" if any_h["checked"] else "unchecked",
                        },
                        "horizons": horizon_summary,
                    }
            return {"run_date": run_date, "currency": "NGN", "unit": "NGN/MT", "unit_note": "NGN per tonne; Eggs NGN per crate of 30 eggs", "forecasts": result}
        except Exception as e:
            logger.warning(f"Postgres forecasts/latest query failed, falling back to JSON: {e}")

    forecast, fname = load_latest_validated()
    run_date = run_date_from_file(fname)
    result = {}
    for name, data in forecast.items():
        vld = data.get("validation", {})
        horizons = data.get("horizons", {})
        if horizon:
            h_data = horizons.get(horizon, {})
            detail = h_data.get("forecast_end_detail", {})
            vals   = h_data.get("ensemble", {}).get("values", [])
            result[name] = {
                "horizon":            horizon,
                "forecast_date":      detail.get("date", ""),
                "forecast_price_ngn": detail.get("price", vals[-1] if vals else 0),
                "pct_change":         detail.get("pct_change_from_today", 0),
                "direction":          detail.get("direction", ""),
                "validation_error":   error_after_pct(vld) or 0,
                "within_target":      vld.get("within_target", False),
            }
        else:
            horizon_summary = {}
            for h in VALID_HORIZONS:
                h_data = horizons.get(h, {})
                detail = h_data.get("forecast_end_detail", {})
                vals   = h_data.get("ensemble", {}).get("values", [])
                horizon_summary[h] = {
                    "date":      detail.get("date", ""),
                    "price":     detail.get("price", vals[-1] if vals else 0),
                    "pct_change": detail.get("pct_change_from_today", 0),
                    "direction": detail.get("direction", ""),
                }
            today_price, today_date = today_anchor(name)
            result[name] = {
                "last_known_price": data.get("last_known_price", 0),
                "last_known_date":  data.get("last_known_date", ""),
                "latest_real_price": latest_real(name, data),
                "start_is_estimate": data.get("start_is_estimate"),
                "start_from":       data.get("start_from"),
                "today_price":      today_price,
                "today_date":       today_date,
                "forecast_basis":   forecast_basis(data),
                "outlook":          forecast_outlook(data),
                "validation":       {
                    "reference_price":  vld.get("reference_price", 0),
                    "error_before_pct": vld.get("error_pct_before", 0),
                    "error_after_pct":  error_after_pct(vld) or 0,
                    "action":           vld.get("correction_applied", ""),
                    "within_target":    vld.get("within_target", False),
                    # "unchecked" (within_target None) = no real price in the
                    # last 45 days to check against; note says how old it is
                    "status":           vld.get("status"),
                    "note":             vld.get("note"),
                    # the real price the forecast was built from (not a check of it)
                    "start_price":      vld.get("start_price"),
                },
                "horizons": horizon_summary,
            }
    return {"run_date": run_date, "currency": "NGN", "unit": "NGN/MT", "unit_note": "NGN per tonne; Eggs NGN per crate of 30 eggs", "forecasts": result}


@app.get("/forecasts/{commodity}", tags=["Forecasts"])
def commodity_forecast(commodity: str):
    """
    Full 6-horizon forecast for one commodity with weekly series and confidence bands.
    For a farm crop (see /farm-prices) it returns that crop's price in the same
    shape, with price_only true and no horizons.
    """
    forecast, fname = load_latest_validated()
    key, data = find_commodity(forecast, commodity)
    if not key:
        farm = farm_price_as_forecast(commodity)
        if farm:
            return farm
        raise HTTPException(status_code=404,
            detail=f"'{commodity}' not found. Available: {list(forecast.keys())}")
    vld = data.get("validation", {})
    horizons = {}
    for h in VALID_HORIZONS:
        h_data = data.get("horizons", {}).get(h, {})
        detail = h_data.get("forecast_end_detail", {})
        vals   = h_data.get("ensemble", {}).get("values", [])
        dates  = h_data.get("dates", [])
        horizons[h] = {
            "forecast_date":  detail.get("date", ""),
            "forecast_price": detail.get("price", vals[-1] if vals else 0),
            "pct_change":     detail.get("pct_change_from_today", 0),
            "direction":      detail.get("direction", ""),
            "weekly_series": [
                {"date": d, "price": v, "lower_ci": lo, "upper_ci": hi}
                for d, v, lo, hi in zip(
                    dates, vals,
                    h_data.get("ensemble", {}).get("lower_ci", vals),
                    h_data.get("ensemble", {}).get("upper_ci", vals),
                )
            ],
        }
    per_kg, unit = price_per_kg(key, data.get("last_known_price", 0))
    today_price, today_date = today_anchor(key)
    today_per_kg = price_per_kg(key, today_price)[0] if today_price else None
    return {
        "commodity":        key,
        "run_date":         run_date_from_file(fname),
        "last_known_price": data.get("last_known_price", 0),
        "last_known_price_per_unit": per_kg,
        "unit_label":       unit,
        "last_known_date":  data.get("last_known_date", ""),
        # The real price the forecast is built from. last_known_price/date
        # above is this week's starting point: the real price itself, or
        # carried forward to this week by the chosen method when it is older
        # (start_is_estimate). start_from is set when there is no recent real
        # price of its own and the start is a labelled estimate instead (yellow
        # maize = white maize's real price x 1.023). today_price below moves
        # along the forecast curve every day the pipeline runs.
        "latest_real_price":      latest_real(key, data),
        "start_is_estimate":      data.get("start_is_estimate"),
        "start_from":             data.get("start_from"),
        "today_price":            today_price,
        "today_price_per_unit":   today_per_kg,
        "today_date":             today_date,
        "currency":         "NGN",
        "forecast_basis":   forecast_basis(data),
        # rising/falling phases with dates, expected high and low (Dec 2026)
        "outlook":          forecast_outlook(data),
        "models_used":      data.get("models_used", []),
        "weights":          data.get("weights", {}),
        "validation":       {
            "reference_price":  vld.get("reference_price", 0),
            "error_before_pct": vld.get("error_pct_before", 0),
            "error_after_pct":  error_after_pct(vld) or 0,
            "action":           vld.get("correction_applied", ""),
            "within_target":    vld.get("within_target", False),
            "status":           vld.get("status"),
            "note":             vld.get("note"),
            "start_price":      vld.get("start_price"),
        },
        "horizons": horizons,
    }


@app.get("/forecasts/{commodity}/{horizon}", tags=["Forecasts"])
def commodity_horizon(commodity: str, horizon: str):
    """Single commodity at one horizon. Chart-ready weekly series with confidence bands."""
    if horizon not in VALID_HORIZONS:
        raise HTTPException(status_code=400, detail=f"Invalid horizon. Valid: {VALID_HORIZONS}")
    forecast, fname = load_latest_validated()
    key, data = find_commodity(forecast, commodity)
    if not key:
        raise HTTPException(status_code=404, detail=f"'{commodity}' not found.")
    h_data = data.get("horizons", {}).get(horizon, {})
    detail = h_data.get("forecast_end_detail", {})
    vals   = h_data.get("ensemble", {}).get("values", [])
    dates  = h_data.get("dates", [])
    per_kg, unit = price_per_kg(key, detail.get("price", vals[-1] if vals else 0))
    return {
        "commodity":          key,
        "horizon":            horizon,
        "run_date":           run_date_from_file(fname),
        "last_known_price":   data.get("last_known_price", 0),
        "forecast_date":      detail.get("date", ""),
        "forecast_price_ngn": detail.get("price", vals[-1] if vals else 0),
        "forecast_price_per_unit": per_kg,
        "unit_label":         unit,
        "pct_change":         detail.get("pct_change_from_today", 0),
        "direction":          detail.get("direction", ""),
        "currency":           "NGN",
        "validation_error":   error_after_pct(data.get("validation", {})) or 0,
        "within_target":      data.get("validation", {}).get("within_target", False),
        "weekly_series": [
            {"date": d, "price": v,
             "price_per_unit": round(v / 1000, 2) if key != "Eggs" else v,
             "lower_ci": lo, "upper_ci": hi}
            for d, v, lo, hi in zip(
                dates, vals,
                h_data.get("ensemble", {}).get("lower_ci", vals),
                h_data.get("ensemble", {}).get("upper_ci", vals),
            )
        ],
    }


@app.get("/zonal/latest", tags=["Zonal Prices"])
def latest_zonal(
    zone: Optional[str] = Query(None, description="Filter by zone e.g. North West"),
    commodity: Optional[str] = Query(None, description="Filter by commodity e.g. Rice"),
):
    """All zonal and state prices. Optional zone or commodity filter."""
    zonal, fname = load_latest_zonal()
    result = zonal
    if zone:
        zone_key = next((k for k in result.get("zones", {}) if k.lower() == zone.lower()), None)
        if not zone_key:
            raise HTTPException(status_code=404,
                detail=f"Zone '{zone}' not found. Available: {list(result.get('zones',{}).keys())}")
        result = {"zones": {zone_key: result["zones"][zone_key]}}
    if commodity:
        target = normalise(commodity)
        filtered = {}
        for zname, zdata in result.get("zones", {}).items():
            fstates = {}
            for sname, sdata in zdata.get("states", {}).items():
                comms = {k: v for k, v in sdata.items() if normalise(k) == target}
                if comms:
                    fstates[sname] = comms
            if fstates:
                filtered[zname] = {"states": fstates, "description": zdata.get("description", "")}
        result = {"zones": filtered}
    return {
        "source_file":      fname,
        "run_date":         zonal.get("run_date", ""),
        "national_anchors": zonal.get("national_anchors", {}),
        "best_sourcing":    zonal.get("best_sourcing", zonal.get("best_market", {})),
        **{k: v for k, v in result.items() if k != "national_anchors"},
    }


def _load_zonal_commodity_from_postgres(commodity_key):
    """
    Raises on any failure — caller falls back to the JSON path. national_
    anchor_price/yesterday_price are the only fields that aren't derivable
    from what the rest of the migration already captured (confirmed
    against real data for 4 commodities); day_change_pct, pct_vs_reference,
    and best_sourcing are all computed from them here rather than stored,
    exactly like the JSON pipeline computes them at write time.
    """
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            WITH latest AS (
                SELECT max(f.time) AS t
                FROM forecasts f
                JOIN commodities c ON c.commodity_id = f.commodity_id
                JOIN locations l ON l.location_id = f.location_id
                WHERE c.name = %s AND l.state = 'National' AND f.horizon_days = 0
            )
            SELECT l.state, l.zone, f.state_price, f.day_change_pct, f.is_primary,
                   f.national_anchor_price, f.yesterday_price, f.reference_price, f.time
            FROM forecasts f
            JOIN commodities c ON c.commodity_id = f.commodity_id
            JOIN locations l ON l.location_id = f.location_id, latest
            WHERE c.name = %s AND f.horizon_days = 0 AND f.time = latest.t
        """, (commodity_key, commodity_key))
        rows = cur.fetchall()
    if not rows:
        raise RuntimeError(f"no zonal Postgres rows for {commodity_key}")
    return rows


@app.get("/zonal/{commodity}", tags=["Zonal Prices"])
def commodity_zonal(commodity: str):
    """State-level prices for one commodity with best sourcing intelligence."""
    key = next((c for c in COMMODITIES if normalise(c) == normalise(commodity)), None)

    if key and db.db_available():
        try:
            rows = _load_zonal_commodity_from_postgres(key)
            factors, defaults = load_factors(), zone_defaults()
            run_date = ""
            national_row = None
            state_prices = {}
            for state, zone, state_price, day_chg, is_primary, anchor, yest, ref_price, time in rows:
                run_date = time.strftime("%Y-%m-%d")
                if state == "National":
                    national_row = (anchor, yest, ref_price)
                    continue
                if state_price is None:
                    continue
                price = float(state_price)
                per_kg, unit = price_per_kg(key, price)
                state_prices[state] = {
                    "zone":           zone,
                    "price_ngn_mt":   price,
                    "price_per_unit": per_kg,
                    "unit_label":     unit,
                    "day_change_pct": float(day_chg) if day_chg is not None else 0,
                    "is_primary":     bool(is_primary),
                    "price_basis":    price_basis(factor_for(state, key, factors, defaults)[1])
                                      if state in defaults else "estimated",
                }
            if national_row is None or not state_prices:
                raise RuntimeError("incomplete zonal Postgres data")

            anchor_raw, yest_raw, ref_raw = national_row
            nat_price = float(anchor_raw) if anchor_raw is not None else 0
            yest      = float(yest_raw) if yest_raw is not None else nat_price
            ref_price = float(ref_raw) if ref_raw is not None else 0
            day_change_pct   = round((nat_price - yest) / yest * 100, 2) if yest else 0
            pct_vs_reference = round((nat_price - ref_price) / ref_price * 100, 2) if ref_price else 0

            all_prices = {f"{s} ({d['zone']})": d["price_ngn_mt"] for s, d in state_prices.items()}
            cheapest = min(all_prices, key=all_prices.get)
            dearest  = max(all_prices, key=all_prices.get)
            best = {
                "best_buy":            cheapest,
                "best_buy_price":      all_prices[cheapest],
                "highest_price":       dearest,
                "highest_price_val":   all_prices[dearest],
                "national_spread_pct": round((all_prices[dearest] - all_prices[cheapest]) / all_prices[cheapest] * 100, 1),
                "all_state_prices":    all_prices,
            }

            per_kg_nat, unit_nat = price_per_kg(key, nat_price)
            return {
                "commodity":             key,
                "run_date":              run_date,
                "national_price_ngn_mt": nat_price,
                "national_price_per_unit": per_kg_nat,
                "unit_label":            unit_nat,
                "day_change_pct":        day_change_pct,
                "pct_vs_reference":      pct_vs_reference,
                "currency":              "NGN",
                "best_sourcing":         best,
                "state_prices":          state_prices,
                "price_basis_note":      PRICE_BASIS_NOTE,
            }
        except Exception:
            pass  # fall through to JSON

    zonal, fname = load_latest_zonal()
    anchors = zonal.get("national_anchors", {})
    key = next((k for k in anchors if normalise(k) == normalise(commodity)), None)
    if not key:
        raise HTTPException(status_code=404, detail=f"'{commodity}' not found in zonal data.")
    state_prices = {}
    for zone_name, zone_data in zonal.get("zones", {}).items():
        for state_name, state_data in zone_data.get("states", {}).items():
            comm_data = state_data.get(key, {})
            price = comm_data.get("state_price") or comm_data.get("price", 0)
            if price:
                per_kg, unit = price_per_kg(key, price)
                state_prices[state_name] = {
                    "zone":           zone_name,
                    "price_ngn_mt":   price,
                    "price_per_unit": per_kg,
                    "unit_label":     unit,
                    "day_change_pct": comm_data.get("day_change_pct", 0),
                    "is_primary":     comm_data.get("is_primary", False),
                    "price_basis":    price_basis(comm_data.get("factor_source")),
                }
    best = zonal.get("best_sourcing", zonal.get("best_market", {})).get(key, {})
    nat_price = anchors.get(key, {}).get("price", 0)
    per_kg_nat, unit_nat = price_per_kg(key, nat_price)
    return {
        "commodity":             key,
        "run_date":              zonal.get("run_date", ""),
        "national_price_ngn_mt": nat_price,
        "national_price_per_unit": per_kg_nat,
        "unit_label":            unit_nat,
        "day_change_pct":        anchors.get(key, {}).get("day_change", 0),
        "day_change_kind":       anchors.get(key, {}).get("change_kind"),
        "pct_vs_reference":      anchors.get(key, {}).get("pct_vs_ref", 0),
        "currency":              "NGN",
        "best_sourcing":         best,
        "state_prices":          state_prices,
        "price_basis_note":      PRICE_BASIS_NOTE,
    }


@app.get("/alerts/latest", tags=["Alerts"])
def latest_alert():
    """Latest validated daily price alert, WhatsApp and email ready."""
    alert_text, fname = load_latest_alert()
    date_str = run_date_from_file(fname)
    return {"date": date_str, "source": fname, "text": alert_text, "format": "WhatsApp / Email ready"}


# ══════════════════════════════════════════════════════════════════════════════
# V2 ENDPOINTS (new)
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/prices/kg", tags=["Prices"])
def all_prices_per_kg():
    """
    All 18 commodity prices in NGN/kg (or NGN/crate for Eggs).
    Includes NGN/MT, NGN/kg, day change, and unit label.
    """
    zonal, fname = load_latest_zonal()
    anchors = zonal.get("national_anchors", {})
    result = []
    for commodity, anchor in anchors.items():
        price_mt = anchor.get("price", 0)
        per_unit, unit = price_per_kg(commodity, price_mt)
        result.append({
            "commodity":      commodity,
            "price_ngn_mt":   price_mt,
            "price_per_unit": per_unit,
            "unit_label":     unit,
            "day_change_pct": anchor.get("day_change", 0),
            "day_change_kind": anchor.get("change_kind"),
            "pct_vs_ref":     anchor.get("pct_vs_ref", 0),
        })
    return {
        "as_of":       zonal.get("run_date", ""),
        "note":        ("Eggs priced per crate (30 eggs); their price_ngn_mt field also holds the "
                        "crate price. All others per kg. Beef, goat, dried fish and eggs are shop prices."),
        "commodities": result,
    }


@app.get("/prices/kg/{commodity}", tags=["Prices"])
def commodity_price_per_kg(commodity: str):
    """Single commodity price in NGN/kg (or NGN/crate for Eggs)."""
    zonal, fname = load_latest_zonal()
    anchors = zonal.get("national_anchors", {})
    key = next((k for k in anchors if normalise(k) == normalise(commodity)), None)
    if not key:
        raise HTTPException(status_code=404, detail=f"'{commodity}' not found.")
    anchor = anchors[key]
    price_mt = anchor.get("price", 0)
    per_unit, unit = price_per_kg(key, price_mt)
    return {
        "commodity":        key,
        "as_of":            zonal.get("run_date", ""),
        "price_ngn_mt":     price_mt,
        "price_per_unit":   per_unit,
        "unit_label":       unit,
        "day_change_pct":   anchor.get("day_change", 0),
        "day_change_kind":  anchor.get("change_kind"),
        "pct_vs_reference": anchor.get("pct_vs_ref", 0),
        "note":             "Eggs are priced per crate of 30 eggs." if key == "Eggs" else "",
    }


@app.get("/index/food", tags=["Intelligence"])
def food_price_index():
    """
    Food Price Index — weighted basket of all 18 commodities.
    Base: 2025 = 100. Includes month-on-month change and commodity breakdown.
    Each breakdown item says whether it is a wholesale or shop price, an
    estimate, or built on an old real price (basket_note sums it up).
    """
    intel, fname = load_latest_intelligence()
    fpi = intel.get("food_price_index", {})
    return {
        "as_of":          intel.get("run_date", ""),
        "value":          fpi.get("value"),
        "base":           fpi.get("base", "2025=100"),
        "mom_change":     fpi.get("mom_change"),
        "mom_change_pct": fpi.get("mom_change_pct"),
        # A weighted basket of the tracked commodities against their real
        # 2025 average prices - mostly wholesale, but beef, goat, dried fish
        # and eggs are shop prices (audit 12 Dec 2026, P11). Not consumer
        # food prices.
        "interpretation": (
            f"Our commodity basket costs {round(fpi.get('value', 100) - 100)}% more than its 2025 average"
            if fpi.get("value", 100) >= 100
            else f"Our commodity basket costs {round(100 - fpi.get('value', 100))}% less than its 2025 average"
        ),
        "basket_note":    fpi.get("basket_note"),
        "weights_note":   fpi.get("weights_note", "Weights set by hand, guided by household spending "
                                                  "shares (NBS 2023/24); not NBS's own weights."),
        "breakdown":      fpi.get("breakdown", {}),
    }


@app.get("/index/volatility", tags=["Intelligence"])
def volatility_index():
    """
    Volatility Index — 30-day rolling price volatility per commodity.
    Aggregate index + leading commodity. Higher = more volatile market.
    """
    intel, fname = load_latest_intelligence()
    vol = intel.get("volatility_index", {})
    return {
        "as_of":              intel.get("run_date", ""),
        "value":              vol.get("value"),
        "leading_commodity":  vol.get("leading_commodity"),
        "interpretation":     vol.get("interpretation"),
        "note":               vol.get("basis", "Coefficient of variation (%) over 30-day rolling window."),
        "per_commodity":      vol.get("per_commodity", {}),
    }


def outlook_sentence(avg):
    """'rise' / 'fall' / 'stay about the same' - a 0.0% average used to read 'fall'."""
    if abs(avg) < DIRECTION_FLAT_PCT:
        return "On average, commodity prices are expected to stay about the same over the next 30 days."
    return (f"On average, commodity prices are expected to {'rise' if avg > 0 else 'fall'} "
            f"by {abs(avg):.1f}% over the next 30 days.")


@app.get("/outlook/30d", tags=["Intelligence"])
def outlook_30d():
    """
    30-Day Outlook — aggregate expected price change across all commodities.
    Derived from monthly horizon forecasts. Includes per-commodity breakdown.
    """
    intel, fname = load_latest_intelligence()
    outlook = intel.get("outlook_30d", {})
    return {
        "as_of":               intel.get("run_date", ""),
        "avg_pct_change":      outlook.get("avg_pct_change"),
        "direction":           outlook.get("direction"),
        "signal":              outlook.get("signal"),
        "interpretation":      outlook_sentence(outlook.get("avg_pct_change") or 0),
        "per_commodity":       outlook.get("per_commodity", {}),
    }


@app.get("/confidence", tags=["Intelligence"])
def model_confidence():
    """
    Each commodity's measured 1-month forecast accuracy on real prices
    (13_select_forecaster.py), graded: A (>=95%), B (>=90%), C (>=80%), D (<80%).
    The same figures as /accuracy and /summary verified_accuracy_pct, not a
    separate measure.
    """
    intel, fname = load_latest_intelligence()
    conf = intel.get("model_confidence", {})
    return {
        "as_of":          intel.get("run_date", ""),
        "avg_pct":        conf.get("avg_pct"),
        "interpretation": conf.get("interpretation"),
        "grade_scale":    {"A": ">=95%", "B": ">=90%", "C": ">=80%", "D": "<80%"},
        "per_commodity":  conf.get("per_commodity", {}),
    }


@app.get("/movers", tags=["Intelligence"])
def market_movers():
    """
    Biggest riser and biggest faller today: the change since the prices
    published at the last update, counting only moves of 0.5% or more
    (smaller changes are the forecast's own drift between real prices).
    Includes price in NGN/MT and NGN/kg. With no such move, commodity is null.
    """
    intel, fname = load_latest_intelligence()
    movers = intel.get("market_movers", {})
    riser  = movers.get("biggest_riser", {})
    faller = movers.get("biggest_faller", {})

    # Enrich with unit price
    for m in [riser, faller]:
        if m and m.get("commodity"):
            p = m.get("price_ngn_mt", 0)
            per_unit, unit = price_per_kg(m["commodity"], p)
            m["price_per_unit"] = per_unit
            m["unit_label"]     = unit

    return {
        "as_of":          intel.get("run_date", ""),
        "biggest_riser":  riser,
        "biggest_faller": faller,
        "note": ("Change since the prices published at the last update (change_since). Only a move of "
                 "0.5% or more counts; with none, commodity is null and day_change_pct is 0."),
    }


@app.get("/alerts/early-warning", tags=["Alerts"])
def early_warning_alerts(
    level: Optional[str] = Query(None, description="Filter: Severe|High|Watch|Normal")
):
    """
    Early warning per commodity: the latest real price against the average of
    the real prices in the last 3 months. Severe >25%, High >15%, Watch >5%
    above it (WFP's alert thresholds; not WFP's ALPS method). Commodities with
    no recent real price are in not_assessed.
    """
    intel, fname = load_latest_intelligence()
    ewa   = intel.get("early_warning_alerts", {})
    alerts = ewa.get("per_commodity", {})

    if level:
        alerts = {k: v for k, v in alerts.items()
                  if v.get("alert_level", "").lower() == level.lower()}

    return {
        "as_of":       intel.get("run_date", ""),
        "summary":     ewa.get("summary", {}),
        "thresholds":  ewa.get("thresholds", {}),
        "methodology": ewa.get("basis", "Latest real price vs its 3-month average"),
        "alerts":      alerts,
        "not_assessed": ewa.get("not_assessed", {}),
    }


@app.get("/shortage-surplus", tags=["Intelligence"])
def shortage_surplus(
    commodity: Optional[str] = Query(None, description="Filter by commodity")
):
    """
    Shortage/surplus score per commodity (0-100), from real prices.
    0 = severe shortage, 50 = balanced, 100 = strong surplus.
    Price vs 3-month average (40%), crop calendar (30%), 4-week trend (30%).
    Commodities without a recent real price are in not_scored.
    """
    intel, fname = load_latest_intelligence()
    scores = intel.get("shortage_surplus", {}).get("per_commodity", {})

    if commodity:
        key = next((k for k in scores if normalise(k) == normalise(commodity)), None)
        if not key:
            raise HTTPException(status_code=404, detail=f"'{commodity}' not found.")
        return {"as_of": intel.get("run_date", ""), commodity: scores[key]}

    return {
        "as_of":          intel.get("run_date", ""),
        "scoring_note":   "0=severe shortage, 50=balanced, 100=strong surplus",
        "methodology":    intel.get("shortage_surplus", {}).get(
                              "methodology", "Price signal 40% + Seasonality 30% + Trend 30%"),
        "per_commodity":  scores,
        "not_scored":     intel.get("shortage_surplus", {}).get("not_scored", {}),
    }


@app.get("/seasonality/{commodity}", tags=["Intelligence"])
def seasonality_profile(commodity: str):
    """
    Monthly seasonality profile for one commodity (months 1-12).
    Score 100 = peak harvest (cheapest prices), 0 = lean season (most expensive).
    """
    intel, fname = load_latest_intelligence()
    profiles = intel.get("seasonality_profiles", {})
    key = next((k for k in profiles if normalise(k) == normalise(commodity)), None)

    # If no seasonality data from season_calendar.csv, use built-in estimates
    # based on known Nigerian agricultural seasonal patterns
    if not key or not profiles.get(key):
        BUILTIN_SEASONALITY = {
            "Maize (white)":  {1:35,2:30,3:40,4:55,5:65,6:75,7:80,8:85,9:90,10:75,11:55,12:40},
            "Maize (yellow)": {1:35,2:30,3:40,4:55,5:65,6:75,7:80,8:85,9:90,10:75,11:55,12:40},
            "Sorghum":        {1:55,2:45,3:40,4:35,5:30,6:35,7:40,8:50,9:70,10:85,11:80,12:65},
            "Rice (local)":   {1:45,2:40,3:35,4:40,5:50,6:60,7:65,8:70,9:80,10:85,11:75,12:55},
            "Rice (foreign)": {1:45,2:40,3:35,4:40,5:50,6:60,7:65,8:70,9:80,10:85,11:75,12:55},
            "Wheat":          {1:70,2:75,3:80,4:85,5:70,6:55,7:45,8:40,9:35,10:40,11:55,12:65},
            "Beans (white)":  {1:50,2:45,3:40,4:50,5:60,6:70,7:75,8:80,9:85,10:80,11:65,12:55},
            "Beans (red)":    {1:50,2:45,3:40,4:50,5:60,6:70,7:75,8:80,9:85,10:80,11:65,12:55},
            "Soybeans":       {1:55,2:50,3:45,4:40,5:45,6:55,7:65,8:75,9:85,10:90,11:75,12:60},
            "Ginger":         {1:60,2:55,3:50,4:45,5:40,6:35,7:30,8:35,9:45,10:65,11:75,12:70},
            "Hibiscus":       {1:65,2:60,3:55,4:50,5:45,6:35,7:30,8:35,9:45,10:60,11:75,12:70},
            "Sesame":         {1:50,2:45,3:40,4:35,5:40,6:50,7:60,8:70,9:85,10:90,11:75,12:60},
            "Cocoa":          {1:45,2:40,3:35,4:30,5:35,6:45,7:55,8:65,9:75,10:85,11:90,12:70},
            "Cashew Nuts":    {1:30,2:35,3:50,4:80,5:90,6:85,7:70,8:55,9:45,10:35,11:30,12:30},
            "Meat (beef)":    {1:55,2:50,3:55,4:60,5:55,6:50,7:45,8:50,9:55,10:60,11:65,12:60},
            "Meat (goat)":    {1:55,2:50,3:55,4:60,5:55,6:50,7:45,8:50,9:55,10:60,11:65,12:60},
            "Fish (dried)":   {1:60,2:65,3:70,4:65,5:55,6:45,7:40,8:45,9:50,10:60,11:65,12:62},
            "Eggs":           {1:55,2:50,3:55,4:60,5:65,6:60,7:55,8:55,9:55,10:60,11:65,12:60},
        }
        # Find matching key case-insensitively
        key = next((k for k in BUILTIN_SEASONALITY if normalise(k) == normalise(commodity)), None)
        if not key:
            raise HTTPException(status_code=404,
                detail=f"Commodity '{commodity}' not found. "
                       f"Available: {list(BUILTIN_SEASONALITY.keys())}")
        profile_data = {str(k): v for k, v in BUILTIN_SEASONALITY[key].items()}
        data_source = "hand-set estimates of the Nigerian crop calendar (not measured from prices)"
    else:
        profile_data = profiles[key]
        data_source = "season_calendar.csv"
    current_month = datetime.now().month
    months = {
        1:"Jan",2:"Feb",3:"Mar",4:"Apr",5:"May",6:"Jun",
        7:"Jul",8:"Aug",9:"Sep",10:"Oct",11:"Nov",12:"Dec"
    }
    profile = profile_data
    enriched = {
        months[int(m)]: {
            "score":          v,
            "is_current":     int(m) == current_month,
            "interpretation": "harvest" if v >= 65 else "lean" if v <= 35 else "normal",
        }
        for m, v in profile.items()
    }
    return {
        "commodity":        key,
        "as_of":            intel.get("run_date", ""),
        "current_month":    months[current_month],
        "current_score":    profile.get(str(current_month), 50),
        "note":             "100=peak harvest (low prices), 0=lean season (high prices)",
        "data_source":      data_source,
        "monthly_profile":  enriched,
    }


@app.get("/spreads", tags=["Zonal Prices"])
def state_price_spreads(
    commodity: Optional[str] = Query(None, description="Filter by commodity")
):
    """
    State price high vs low spread per commodity.
    Shows cheapest state, most expensive state, and % spread between them.
    """
    intel, fname = load_latest_intelligence()
    spreads = intel.get("state_spreads", {})

    if commodity:
        key = next((k for k in spreads if normalise(k) == normalise(commodity)), None)
        if not key:
            raise HTTPException(status_code=404, detail=f"'{commodity}' not found.")
        return {"as_of": intel.get("run_date", ""), **{key: spreads[key]}}

    return {
        "as_of":   intel.get("run_date", ""),
        "note":    ("spread_pct = (high_price - low_price) / low_price * 100, across all 12 states. "
                    "Most state prices use an estimated gap to the national price (high_is_estimate, "
                    "low_is_estimate, states_estimated); measured_spread_pct uses measured states only."),
        "spreads": spreads,
    }


@app.get("/arbitrage", tags=["Trade Intelligence"])
def all_arbitrage(
    viable_only: bool = Query(False, description="Return only routes with positive net arbitrage")
):
    """
    Net arbitrage per kg after freight, between the cheapest and dearest
    state whose price gap to the national price is measured (not estimated).
    Road distance as /routes. Freight is an estimate (freight_rate).
    Commodities without 2 measured states are in not_computed.
    """
    intel, fname = load_latest_intelligence()
    arb = intel.get("arbitrage", {})
    if viable_only:
        arb = {k: v for k, v in arb.items() if v.get("viable", False)}
    return {
        "as_of":             intel.get("run_date", ""),
        "freight_rate":      FREIGHT_LABEL,
        "note":              "Net arbitrage = gross price spread/kg minus freight cost/kg",
        "basis":             intel.get("arbitrage_basis"),
        "viable_routes":     sum(1 for v in arb.values() if v.get("viable")),
        "per_commodity":     arb,
        "not_computed":      intel.get("arbitrage_not_computed", {}),
    }


@app.get("/arbitrage/{commodity}", tags=["Trade Intelligence"])
def commodity_arbitrage(commodity: str):
    """Net arbitrage detail for one commodity — best source, best destination, net margin."""
    intel, fname = load_latest_intelligence()
    arb = intel.get("arbitrage", {})
    key = next((k for k in arb if normalise(k) == normalise(commodity)), None)
    if not key:
        raise HTTPException(status_code=404,
            detail=f"No arbitrage data for '{commodity}'. Available: {list(arb.keys())}")
    return {
        "as_of":     intel.get("run_date", ""),
        "commodity": key,
        **arb[key],
    }


@app.get("/intelligence/latest", tags=["Intelligence"])
def latest_intelligence():
    """
    Full intelligence bundle — all metrics in one response.
    Includes FPI, volatility, 30d outlook, confidence, movers,
    early warning alerts, shortage scores, seasonality, spreads, and arbitrage.
    """
    intel, fname = load_latest_intelligence()
    return {
        "as_of":             intel.get("run_date", ""),
        "generated_at":      intel.get("generated_at", ""),
        "source_validated":  intel.get("source_validated", ""),
        "food_price_index":  intel.get("food_price_index", {}),
        "volatility_index":  intel.get("volatility_index", {}),
        "outlook_30d":       intel.get("outlook_30d", {}),
        "model_confidence":  intel.get("model_confidence", {}),
        "market_movers":     intel.get("market_movers", {}),
        "early_warning":     intel.get("early_warning_alerts", {}),
        "shortage_surplus":  intel.get("shortage_surplus", {}),
        "state_spreads":     intel.get("state_spreads", {}),
        "arbitrage":         intel.get("arbitrage", {}),
        "prices_with_units": intel.get("prices_with_units", {}),
    }


# ── Run locally ─────────────────────────────────────────────────────────────


@app.get("/supply", tags=["Trade Intelligence"])
def supply_availability(
    zone: Optional[str] = Query(None, description="Filter by zone e.g. North West"),
):
    """
    Supply availability per zone per commodity.
    Returns Tight / Balanced / Surplus label + numeric score (0-100).
    Derived from shortage/surplus scores in the intelligence layer.

    Score interpretation:
      0-30:  Shortage / Tight supply
      31-64: Balanced
      65-100: Surplus
    """
    intel, fname = load_latest_intelligence()
    scores = intel.get("shortage_surplus", {}).get("per_commodity", {})
    zonal,  zf   = load_latest_zonal()
    zones_data   = zonal.get("zones", {})

    ZONE_LIST = [
        "North West", "North Central", "North East",
        "South West", "South East", "South South"
    ]

    # Filter zones if requested
    if zone:
        match = next((z for z in ZONE_LIST if z.lower() == zone.lower()), None)
        if not match:
            raise HTTPException(
                status_code=404,
                detail=f"Zone '{zone}' not found. Available: {ZONE_LIST}"
            )
        ZONE_LIST = [match]

    result = {}
    for zone_name in ZONE_LIST:
        zone_commodities = {}
        zone_data = zones_data.get(zone_name, {})

        for commodity, score_data in scores.items():
            # Get the zone-specific price to adjust the national score
            zone_states = zone_data.get("states", {})
            zone_prices, measured = [], 0
            for state_data in zone_states.values():
                p = state_data.get(commodity, {}).get("state_price", 0)
                if p > 0:
                    zone_prices.append(p)
                    measured += state_data.get(commodity, {}).get("factor_source", "estimated") != "estimated"

            national_score = score_data.get("score", 50)

            # Adjust score slightly by zone price vs national price
            national_anchor = zonal.get("national_anchors", {}).get(commodity, {})
            nat_price = national_anchor.get("price", 0)
            if zone_prices and nat_price > 0:
                zone_avg = sum(zone_prices) / len(zone_prices)
                price_ratio = zone_avg / nat_price
                # Higher zone price = tighter supply in that zone
                zone_score = round(national_score * (2 - price_ratio), 1)
                zone_score = max(0, min(100, zone_score))
            else:
                zone_score = national_score

            label = score_data.get("label", "Balanced")
            # Recalculate label from zone-adjusted score
            if zone_score >= 65:
                zone_label = "Surplus"
            elif zone_score >= 31:
                zone_label = "Balanced"
            else:
                zone_label = "Tight"

            zone_commodities[commodity] = {
                "score":          zone_score,
                "label":          zone_label,
                "national_score": national_score,
                # the zone adjustment rests on state prices; most use an
                # estimated gap to the national price (audit 12 Dec 2026, P8)
                "zone_price_basis": ("measured" if zone_prices and measured == len(zone_prices)
                                     else "estimated" if measured == 0 else "partly estimated"),
                "color":          "#4CAF50" if zone_label == "Surplus"
                                  else "#FF8C00" if zone_label == "Tight"
                                  else "#2196F3",
            }

        # Zone summary
        labels = [v["label"] for v in zone_commodities.values()]
        result[zone_name] = {
            "commodities": zone_commodities,
            "summary": {
                "tight":    labels.count("Tight"),
                "balanced": labels.count("Balanced"),
                "surplus":  labels.count("Surplus"),
                "dominant": max(set(labels), key=labels.count) if labels else "Balanced",
            }
        }

    return {
        "as_of":        intel.get("run_date", ""),
        "methodology":  "Score 0-30=Tight, 31-64=Balanced, 65-100=Surplus. National score from real "
                        "prices (see /shortage-surplus), adjusted by the zone's price vs the national "
                        "price; zone_price_basis says whether the zone's state prices are measured.",
        "zones":        result,
        "not_scored":   intel.get("shortage_surplus", {}).get("not_scored", {}),
    }


@app.get("/supply/{zone}", tags=["Trade Intelligence"])
def supply_by_zone(zone: str):
    """Supply availability for a specific zone — all commodities with score and label."""
    return supply_availability(zone=zone)


@app.get("/routes", tags=["Trade Intelligence"])
def route_distances():
    """
    All state-to-state route distances and freight cost estimates.
    Distances: pipeline/routes_table.py (the same table /arbitrage uses).
    Freight: an estimate (freight_rate_basis).
    Useful for the route cost calculator on the trade tools page.
    """
    from pipeline.routes_table import STATES, road_distance

    routes = []
    all_states = list(STATES.keys())
    for i, origin in enumerate(all_states):
        for dest in all_states[i+1:]:
            dist, method = road_distance(origin, dest)
            freight_per_kg = round(FREIGHT_NGN_PER_KG_PER_100KM * dist / 100, 2)
            routes.append({
                "origin":           origin,
                "origin_zone":      STATES[origin]["zone"],
                "destination":      dest,
                "destination_zone": STATES[dest]["zone"],
                "distance_km":      dist,
                "freight_ngn_per_kg": freight_per_kg,
                "freight_ngn_per_mt": round(freight_per_kg * 1000, 0),
                "method":           method,
            })

    return {
        "freight_rate_basis": FREIGHT_LABEL,
        "note":               "Distances are road km between state capitals; pairs not in the table "
                              "are estimated through Kano (method). Actual routes may vary.",
        "total_routes":       len(routes),
        "states":             STATES,
        "routes":             routes,
    }


@app.get("/routes/{origin}/{destination}", tags=["Trade Intelligence"])
def route_detail(origin: str, destination: str):
    """
    Freight cost for a specific origin-destination pair.
    Also shows which commodities make financial sense to trade on this route
    based on current arbitrage data.
    """
    # Get route data
    all_routes = route_distances()
    route = next(
        (r for r in all_routes["routes"]
         if (r["origin"].lower() == origin.lower() and
             r["destination"].lower() == destination.lower()) or
            (r["origin"].lower() == destination.lower() and
             r["destination"].lower() == origin.lower())),
        None
    )

    if not route:
        raise HTTPException(
            status_code=404,
            detail=f"No route found between '{origin}' and '{destination}'. "
                   f"Available states: {list(all_routes['states'].keys())}"
        )

    # Margin per commodity on THIS route, from the two states' prices. It used
    # to list any commodity whose best trade merely touched one of the two
    # states, with that other trade's margin: Kano-Kaduna showed ginger
    # "viable" on the Kaduna-to-Lagos margin (audit 12 Dec 2026, P2). Only
    # states whose price gap to the national price is measured are used.
    viable_on_route, not_compared = [], []
    try:
        zonal, _ = load_latest_zonal()
        o_name, d_name = route["origin"], route["destination"]
        state_data = {}
        for zone_data in zonal.get("zones", {}).values():
            for st, sd in zone_data.get("states", {}).items():
                if st in (o_name, d_name):
                    state_data[st] = sd
        for commodity in COMMODITIES:
            if commodity == "Eggs":
                continue    # per crate: no per-kg freight basis
            o = state_data.get(o_name, {}).get(commodity, {})
            d = state_data.get(d_name, {}).get(commodity, {})
            if not o.get("state_price") or not d.get("state_price"):
                continue
            if "estimated" in (o.get("factor_source", "estimated"), d.get("factor_source", "estimated")):
                not_compared.append(commodity)
                continue
            cheap, dear = (o_name, d_name) if o["state_price"] <= d["state_price"] else (d_name, o_name)
            gross = abs(d["state_price"] - o["state_price"]) / 1000
            net = gross - route["freight_ngn_per_kg"]
            viable_on_route.append({
                "commodity":              commodity,
                "buy_in":                 cheap,
                "sell_in":                dear,
                "gross_arbitrage_ngn_kg": round(gross, 2),
                "route_freight_ngn_kg":   route["freight_ngn_per_kg"],
                "net_arbitrage_ngn_kg":   round(net, 2),
                "viable":                 net > 0,
            })
        viable_on_route.sort(key=lambda x: x["net_arbitrage_ngn_kg"], reverse=True)
    except Exception:
        viable_on_route = []

    return {
        "route":            route,
        "commodities_to_trade": viable_on_route,
        "not_compared":     not_compared,
        "not_compared_note": ("Prices in one or both states use an estimated gap to the national price, "
                              "so no margin is shown."),
        "interpretation":   (
            f"Transporting goods from {route['origin']} to {route['destination']} "
            f"costs NGN {route['freight_ngn_per_kg']:.2f}/kg over {route['distance_km']}km."
        ),
    }



# ══════════════════════════════════════════════════════════════════════════════
# V3 ENDPOINTS — History, Alerts CRUD, Meta, Documentation
# ══════════════════════════════════════════════════════════════════════════════

from typing import List
from fastapi import Depends
from auth import get_current_user_email

# Alerts used to live in outputs/alerts/saved_alerts.json — a single file
# anyone could read or write, with no concept of who an alert belonged to.
# Now backed by Postgres (users/alerts tables) and gated behind a verified
# Google login (auth.py) on every endpoint below. Unlike /history and the
# other Postgres-backed reads, there is deliberately NO JSON-file fallback
# here: a fallback that served the old unscoped file would silently undo
# the entire point of adding auth. If Postgres isn't reachable, these
# endpoints return 503 rather than quietly degrading to "everyone's data,
# no login required."

def _get_or_create_user(email: str) -> int:
    """Look up a user by verified email, creating the row on first use."""
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT user_id FROM users WHERE email = %s", (email,))
        row = cur.fetchone()
        if row:
            return row[0]
        cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING user_id", (email,))
        user_id = cur.fetchone()[0]
        conn.commit()
        return user_id


def _resolve_commodity_id(cur, name: str):
    cur.execute("SELECT commodity_id, name FROM commodities WHERE LOWER(name) = LOWER(%s)", (name,))
    row = cur.fetchone()
    return row if row else (None, None)


def _latest_national_price(cur, commodity_id: int):
    cur.execute("""
        SELECT p.price FROM prices p
        JOIN locations l ON l.location_id = p.location_id
        WHERE p.commodity_id = %s AND l.state = 'National'
        ORDER BY p.time DESC LIMIT 1
    """, (commodity_id,))
    row = cur.fetchone()
    return float(row[0]) if row else 0.0


def _serialize_alert(row):
    (alert_id, commodity, direction, threshold, label, active,
     created_at, last_checked_at, triggered_at, triggered_price) = row
    return {
        "id":              alert_id,
        "commodity":       commodity,
        "direction":       direction,
        "threshold_price": float(threshold),
        "label":           label,
        "active":          active,
        "created_at":      created_at.isoformat() if created_at else None,
        "last_checked":    last_checked_at.isoformat() if last_checked_at else None,
        "triggered":       triggered_at is not None,
        "triggered_at":    triggered_at.isoformat() if triggered_at else None,
        "triggered_price": float(triggered_price) if triggered_price is not None else None,
    }


MASTER_PATH = os.path.join(BASE_DIR, "data", "processed", "agrolinking_master.csv")

def _load_history_from_postgres(commodities=None, start=None, end=None):
    """
    Query prices directly, filtered server-side by commodity/date range.
    Raises on any failure — callers fall back to the CSV path, per db.py's
    contract. Returns the same (commodity, date, price_ngn_mt) shape as
    the CSV path so downstream pandas code doesn't need to know which
    source ran.
    """
    import pandas as pd
    with db.get_conn() as conn, conn.cursor() as cur:
        sql = """
            SELECT c.name AS commodity, p.time AS date, p.price AS price_ngn_mt,
                   p.source AS data_source
            FROM prices p
            JOIN commodities c ON c.commodity_id = p.commodity_id
            JOIN locations   l ON l.location_id  = p.location_id
            WHERE l.state = 'National'
        """
        params = []
        if commodities:
            sql += " AND c.name = ANY(%s)"
            params.append(list(commodities))
        if start:
            sql += " AND p.time >= %s"
            params.append(start)
        if end:
            sql += " AND p.time <= %s"
            params.append(end)
        sql += " ORDER BY c.name, p.time"
        cur.execute(sql, params)
        rows = cur.fetchall()
    df = pd.DataFrame(rows, columns=["commodity", "date", "price_ngn_mt", "data_source"])
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df["price_ngn_mt"] = df["price_ngn_mt"].astype(float)
    return df


def _load_history_from_csv(commodities=None, start=None, end=None):
    """
    Fallback path — identical to the original CSV-only load_master_history,
    with the same optional filters applied in pandas instead of SQL so the
    two paths can be swapped without callers noticing.
    """
    import pandas as pd
    if not os.path.exists(MASTER_PATH):
        raise HTTPException(status_code=404, detail="Master dataset not found on server.")
    df = pd.read_csv(MASTER_PATH, parse_dates=["date"])
    df = df.dropna(subset=["date", "price_ngn_mt"])
    df = df[df["record_type"] != "forecast"]
    if commodities:
        df = df[df["commodity"].isin(commodities)]
    if start:
        df = df[df["date"] >= start]
    if end:
        df = df[df["date"] <= end]
    return df[["commodity", "date", "price_ngn_mt", "data_source"]]


# What each stored data_source means for someone reading a price chart.
# Lower rank = stronger evidence; a weekly/monthly point takes the strongest
# source among the rows it averages.
SOURCE_CATEGORY = {
    "Agricome": "real", "WFP": "real", "Agrolinking_primary": "real", "AFEX": "real", "FEWS_NET": "real",
    "WFP_provisional": "provisional",
    "Web_search": "web",
    "Agrolinking_validated": "model",
    "WB_RTP_estimate": "estimate",
    "Sibling_estimate": "estimate",
    "Interpolated": "interpolated",
}
SOURCE_RANK = {"real": 0, "provisional": 1, "web": 2, "model": 3, "estimate": 4, "interpolated": 5,
               "synthetic": 6, "other": 7}     # whole numbers: history buckets map back with int()
# "real", "provisional" and "web" are all built from REAL observed market
# prices - they differ in where we got them and, for "provisional", in how many
# markets have reported yet. Everything else is an estimate of some kind.
SOURCE_LEGEND = {
    "real":         "Real price - from our data partners (Agricome, WFP, FEWS NET, AFEX exchange, Agrolinking field data)",
    "provisional":  "Real prices, provisional - WFP is still collecting this month and not all its markets have "
                    "reported; replaced when WFP completes the month",
    "web":          "Real price - published online by a named, dated source and cross-checked",
    "model":        "Estimate - the platform's daily figure between real prices, anchored to the latest one",
    "estimate":     "Estimate, where no real price exists - World Bank Real-Time Prices model, or a closely "
                    "related commodity's real price x their measured price ratio (yellow maize = white maize x 1.023)",
    "interpolated": "Estimate - filled in between two real prices",
    "synthetic":    "Estimate - rebuilt from international prices x FX (no Nigerian market data for this period)",
    "other":        "Other",
}
OBSERVED = {"real", "provisional", "web"}
# Display names for data_source values that are not separate feeds in SOURCE_INFO.
SOURCE_DISPLAY = {"WFP_provisional": "WFP Nigeria Food Price Monitor (provisional month)"}

# State prices are the national price x a state price gap. Only some gaps are
# measured from market data - say which, so an estimate isn't shown as fact.
PRICE_BASIS_NOTE = {
    "national":  "National price",
    "measured":  "National price x this state's measured price gap (FEWS NET 2023-26 or WFP 2019-23 wholesale market prices)",
    "estimated": "National price x an estimated price gap for this state (not yet measured from market data)",
}


def price_basis(source):
    return "measured" if str(source or "").startswith("measured") else "estimated"


def source_category(data_source) -> str:
    s = str(data_source)
    if s in SOURCE_CATEGORY:
        return SOURCE_CATEGORY[s]
    if s.startswith("Synthetic"):
        return "synthetic"
    return "other"


def load_master_history(commodities=None, start=None, end=None):
    """
    Real (non-forecast) historical price rows, optionally filtered to
    specific canonical commodity names and/or a date range. Tries Postgres
    first — filtered server-side, so a single-commodity request doesn't
    load and parse the entire multi-year master CSV on every call, the
    original version's main scaling problem. Falls back to the CSV on any
    Postgres failure (not configured, unreachable, bad query) — the API
    keeps working exactly as before in that case, just slower.
    """
    if db.db_available():
        try:
            return _load_history_from_postgres(commodities, start, end)
        except Exception as e:
            logger.warning(f"Postgres history query failed, falling back to CSV: {e}")
    return _load_history_from_csv(commodities, start, end)


# ── Historical time-series ─────────────────────────────────────────────────

# Registered below /history/compare and /history/fpi — see the
# app.get(...)(commodity_history) call after fpi_history. FastAPI matches
# routes in registration order, so registering this one first made
# "compare" and "fpi" get captured as commodity names.
def commodity_history(
    commodity: str,
    days: Optional[int] = Query(90, ge=1, le=3650, description="Number of days back (default 90)"),
    from_date: Optional[str] = Query(None, description="Start date YYYY-MM-DD"),
    to_date: Optional[str]   = Query(None, description="End date YYYY-MM-DD (default today)"),
    resolution: Optional[str] = Query("weekly", description="daily or weekly"),
    state: Optional[str] = Query(None, description="Show one state's prices, e.g. Lagos - the same basis as that state's current price"),
):
    """
    Historical price series for one commodity from the master dataset.
    Returns price array suitable for sparklines and charts.
    Date range: 2016 to today. All prices in NGN/MT.

    Examples:
      /history/Rice?days=90
      /history/Ginger?from_date=2026-01-01&to_date=2026-07-19
      /history/Maize%20(white)?days=30&resolution=daily
      /history/Sesame?state=Lagos

    With state, every price is the national price x that state's price gap,
    so the chart matches the state's current price. price_basis says whether
    the gap is measured or estimated; each point's source describes the
    national price underneath.
    """
    # Resolve against the canonical commodity list (config.settings) rather
    # than deriving valid names from the dataset itself — avoids a full
    # data load just to answer "is this a real commodity name".
    key = next((c for c in COMMODITIES if c.lower() == commodity.lower()), None)
    if not key:
        raise HTTPException(
            status_code=404,
            detail=f"Commodity '{commodity}' not found. Available: {COMMODITIES}"
        )

    # Date filtering
    today = datetime.now()
    if from_date:
        try:
            start = datetime.strptime(from_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="from_date must be YYYY-MM-DD")
    else:
        start = today - timedelta(days=days)

    if to_date:
        try:
            end = datetime.strptime(to_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="to_date must be YYYY-MM-DD")
    else:
        end = today

    factor, basis = 1.0, "national"
    if state:
        found = factor_for(state, key)
        if found is None:
            raise HTTPException(status_code=404,
                detail=f"State '{state}' not found. Available: {sorted(zone_defaults())}")
        factor, basis = found[0], price_basis(found[1])
        state = next(s for s in zone_defaults() if s.lower() == state.lower())

    import pandas as pd
    sub = load_master_history(commodities=[key], start=start, end=end)
    sub = sub.sort_values("date")
    sub["source_rank"] = sub["data_source"].map(source_category).map(SOURCE_RANK)
    raw_real = sub.loc[sub["source_rank"] <= SOURCE_RANK["web"], "date"]   # real, provisional or web
    last_real_date = raw_real.max().strftime("%Y-%m-%d") if len(raw_real) else None

    # Resample (price averaged as before; source = strongest in the bucket)
    if resolution in ("weekly", "monthly"):
        g = sub.set_index("date").resample("W" if resolution == "weekly" else "ME")
        sub = pd.DataFrame({"price_ngn_mt": g["price_ngn_mt"].mean(),
                            "source_rank": g["source_rank"].min()}).dropna(subset=["price_ngn_mt"]).reset_index()
    rank_to_cat = {v: k for k, v in SOURCE_RANK.items()}
    sources = [rank_to_cat.get(int(r), "other") if pd.notna(r) else "other" for r in sub["source_rank"]]

    if len(sub) == 0:
        raise HTTPException(status_code=404,
            detail=f"No data for '{key}' in the requested date range.")

    prices = (sub["price_ngn_mt"] * factor).tolist()
    dates  = sub["date"].dt.strftime("%Y-%m-%d").tolist()
    per_kg, unit = price_per_kg(key, prices[-1] if prices else 0)

    # Sparkline (last 7 points regardless of resolution)
    sparkline = [{"date": d, "price": round(p, 0), "source": src}
                 for d, p, src in zip(dates[-7:], prices[-7:], sources[-7:])]
    real_dates = [d for d, src in zip(dates, sources) if src in OBSERVED]

    # Stats
    pct_change_period = round((prices[-1] - prices[0]) / prices[0] * 100, 2) if len(prices) >= 2 else 0

    return {
        "commodity":          key,
        "location":           state or "National",
        "price_factor":       round(factor, 3),
        "price_basis":        basis,
        "price_basis_note":   PRICE_BASIS_NOTE[basis],
        "from_date":          dates[0] if dates else "",
        "to_date":            dates[-1] if dates else "",
        "resolution":         resolution,
        "data_points":        len(dates),
        "currency":           "NGN",
        "unit":               "NGN/MT",
        "latest_price_ngn_mt": round(prices[-1], 0) if prices else 0,
        "latest_price_per_unit": per_kg,
        "unit_label":         unit,
        "pct_change_period":  pct_change_period,
        "min_price":          round(min(prices), 0),
        "max_price":          round(max(prices), 0),
        "avg_price":          round(sum(prices)/len(prices), 0),
        "sparkline":          sparkline,
        # Where each point comes from - see source_legend. Lets the dashboard
        # show observed prices differently from estimates and filled gaps.
        "real_points":        len(real_dates),
        "real_share_pct":     round(len(real_dates) / len(dates) * 100, 1) if dates else 0,
        "last_real_date":     last_real_date,   # actual date, not the week/month bucket
        "source_legend":      SOURCE_LEGEND,
        "series": [
            {"date": d, "price_ngn_mt": round(p, 0),
             "price_per_unit": round(p/1000, 2) if key != "Eggs" else round(p, 0),
             "source": src}
            for d, p, src in zip(dates, prices, sources)
        ],
    }


def load_latest_drivers():
    files = sorted(glob.glob(os.path.join(BASE_DIR, "outputs", "intelligence", "drivers_*.json")))
    if not files:
        raise HTTPException(status_code=404, detail="No price drivers yet - they are built by the daily pipeline.")
    with open(files[-1], encoding="utf-8") as f:
        return json.load(f)


@app.get("/drivers", tags=["Price Drivers"])
def price_drivers_overview():
    """
    What is happening to the factors behind each commodity's price: weather
    (MET Norway forecast for the coming days vs normal in its zones), season (pattern
    measured on real prices), fuel (WFP petrol), exchange rate and food
    inflation (CBN). One row per commodity with a short summary and, per
    factor: status (current / stale / not measured), relevance for that
    commodity (high / medium / low), the factor's own direction, and a
    price_effect only where it is measured (today: the season).
    Full cards with readings, sources and dates: /drivers/{commodity}.
    Built daily by pipeline/price_drivers.py.
    """
    rep = load_latest_drivers()
    rows = {}
    for c, e in rep.get("commodities", {}).items():
        rows[c] = {"summary": e.get("summary"), "group": e.get("group"),
                   "factors": {f: {k: card.get(k) for k in ("status", "relevance", "factor_direction",
                                                            "price_effect", "reading")}
                               for f, card in e.get("factors", {}).items()}}
    return {"as_of": rep.get("as_of"), "commodities": rows,
            "rules": "Price effects are shown only where measured on real prices; other factors show "
                     "their own movement and why they matter for the commodity."}


@app.get("/drivers/{commodity}", tags=["Price Drivers"])
def commodity_price_drivers(commodity: str):
    """Full factor cards for one commodity: reading, change, relevance, why it matters, source and date."""
    rep = load_latest_drivers()
    key = next((c for c in rep.get("commodities", {}) if c.lower() == commodity.lower()), None)
    if not key:
        raise HTTPException(status_code=404,
                            detail=f"'{commodity}' not found. Available: {sorted(rep.get('commodities', {}))}")
    return {"as_of": rep.get("as_of"), "commodity": key, **rep["commodities"][key]}


def load_latest_weather():
    files = sorted(glob.glob(os.path.join(BASE_DIR, "outputs", "intelligence", "weather_*.json")))
    if not files:
        raise HTTPException(status_code=404, detail="No weather report yet - it is built by the daily pipeline.")
    with open(files[-1], encoding="utf-8") as f:
        return json.load(f)


WEATHER_META = ("as_of", "issued_at", "source", "attribution", "license", "days")


@app.get("/weather/today", tags=["Weather"])
def weather_today(
    zone: Optional[str] = Query(None, description="Only one zone, e.g. North West"),
    main_cities_only: bool = Query(False, description="Only each zone's main city (6 places)"),
):
    """
    Today's weather report: today and the next 6 days for 23 places (the
    capitals of the main growing states and each zone's main city), grouped
    by zone. Per day: condition in plain words, MET Norway icon symbol (free
    icons: github.com/metno/weathericons), high and low (C), rain (mm), wind
    (km/h) and humidity (%). Built every morning by pipeline/weather_report.py.
    Show the credit "Data from MET Norway" wherever this is displayed.
    """
    rep = load_latest_weather()
    places = rep.get("report", [])
    if zone:
        places = [p for p in places if p["zone"].lower() == zone.lower()]
    if main_cities_only:
        places = [p for p in places if p.get("zone_main_city")]
    return {**{k: rep.get(k) for k in WEATHER_META}, "places": places}


@app.get("/weather/{commodity}", tags=["Weather"])
def commodity_weather(commodity: str):
    """
    The weather card for one commodity: its main producing states, a 7-day
    strip (most common condition across them, average high/low and rain, and
    which states expect rain), each state's own days, a one-line outlook and
    a one-line general guidance for the time of year. Weather is context only:
    it is not used in the price forecast.
    """
    rep = load_latest_weather()
    key = next((c for c in rep.get("commodities", {}) if c.lower() == commodity.lower()), None)
    if not key:
        raise HTTPException(status_code=404,
                            detail=f"'{commodity}' not found. Available: {sorted(rep.get('commodities', {}))}")
    return {**{k: rep.get(k) for k in WEATHER_META}, "commodity": key, **rep["commodities"][key]}


def load_latest_farm_prices():
    files = sorted(glob.glob(os.path.join(INTEL_DIR, "farm_prices_*.json")))
    if not files:
        raise HTTPException(status_code=404, detail="No farm crop prices yet - they are built by the daily pipeline.")
    with open(files[-1], encoding="utf-8") as f:
        return json.load(f)


def find_farm_crop(rep: dict, name: str):
    target = normalise(name)
    for crop, entry in rep.get("crops", {}).items():
        if target == crop.lower() or target in entry.get("aliases", []):
            return crop, entry
    return None, None


def farm_zone(rep: dict, state: Optional[str]):
    """(state, zone) for a state name; 404 for a name that is not a Nigerian state."""
    if not state:
        return None, None
    s = state.strip().lower()
    s = rep.get("state_aliases", {}).get(s, s).lower()
    match = next((st for st in rep.get("state_zones", {}) if st.lower() == s), None)
    if not match:
        raise HTTPException(status_code=404,
                            detail=f"'{state}' is not a state we know. Known: {sorted(rep.get('state_zones', {}))}")
    return match, rep["state_zones"][match]


@app.get("/farm-prices", tags=["Farm prices"])
def farm_prices(state: Optional[str] = Query(None, description="The farm's state, e.g. Kano: picks its zone's price")):
    """
    Naira per kg for the crops AgLens values on farms but PIS does not
    forecast: cassava, yam, groundnut, tomato, sweet potato, onion, pepper,
    each in the form the farmer sells. Each price has its date, age, source,
    level (wholesale, bulk bag or retail), where it is from, and the basis it
    was chosen on (same zone, national, another zone). These are market
    prices, not farm-gate prices. A crop with no current real price has
    price null and a note saying why. Built every morning by
    pipeline/farm_prices.py.
    """
    rep = load_latest_farm_prices()
    state, zone = farm_zone(rep, state)
    return {"as_of": rep["as_of"], "unit": rep["unit"], "about": rep["about"], "state": state, "zone": zone,
            "crops": {c: {"form": e["form"], "price": e["by_zone"][zone] if zone else e["headline"], "note": e["note"]}
                      for c, e in rep["crops"].items()}}


@app.get("/farm-prices/{crop}", tags=["Farm prices"])
def farm_price(crop: str,
               state: Optional[str] = Query(None, description="The farm's state, e.g. Kano: picks its zone's price")):
    """
    One crop's price per kg (see /farm-prices), its price in every zone, and
    the other varieties its sources list (hybrid tomatoes, dry-season onions,
    rodo and shombo pepper) for comparison.
    """
    rep = load_latest_farm_prices()
    key, entry = find_farm_crop(rep, crop)
    if not key:
        raise HTTPException(status_code=404, detail=f"'{crop}' not found. Available: {list(rep.get('crops', {}))}")
    state, zone = farm_zone(rep, state)
    return {"as_of": rep["as_of"], "unit": rep["unit"], "about": rep["about"], "crop": key, "form": entry["form"],
            "state": state, "zone": zone, "price": entry["by_zone"][zone] if zone else entry["headline"],
            "note": entry["note"], "by_zone": entry["by_zone"], "other_items": entry["other_items"],
            "max_age_days": rep["max_age_days"], "sources": rep["sources"]}


def farm_price_as_forecast(name: str):
    """
    A farm crop's headline price in the /forecasts/{commodity} shape, so AgLens
    reads it the way it reads every PIS price. Price only: horizons is empty.
    start_is_estimate is true when the price is more than a week old (AgLens
    then calls it the last real price, not a fresh one). None when `name` is
    not a farm crop.
    """
    try:
        rep = load_latest_farm_prices()
    except HTTPException:
        return None
    key, entry = find_farm_crop(rep, name)
    if not key:
        return None
    p = entry["headline"]
    if not p:
        raise HTTPException(status_code=404, detail=f"No current price for {key}. {entry['note']}")
    per_kg = p["price_ngn_per_kg"]
    return {
        "commodity": key, "run_date": rep["as_of"], "price_only": True,
        "last_known_price": per_kg * 1000, "last_known_price_per_unit": per_kg, "unit_label": "NGN/kg",
        "last_known_date": p["price_date"],
        "latest_real_price": {"price": per_kg * 1000, "price_per_unit": per_kg, "date": p["price_date"],
                              "source": p["source"], "kind": "real" if p["source_key"] == "WFP" else "web",
                              "price_type": p["price_type"]},
        "start_is_estimate": p["age_days"] > 7,
        "today_price": per_kg * 1000, "today_price_per_unit": per_kg, "today_date": rep["as_of"],
        "currency": "NGN", "horizons": {},
        "price_type": p["price_type"], "is_farm_gate": p["is_farm_gate"], "price_label": p["label"],
        "farm_price": {"form": entry["form"], **p, "note": entry["note"]},
    }


def farm_crops_as_commodities():
    """/commodities rows for the farm crops that have a current price (only with ?include=farm_crops)."""
    try:
        rep = load_latest_farm_prices()
    except HTTPException:
        return []
    rows = []
    for crop, entry in rep.get("crops", {}).items():
        p = entry.get("headline")
        if not p:
            continue
        rows.append({
            "commodity": crop, "price_ngn_mt": p["price_ngn_per_kg"] * 1000, "price_per_unit": p["price_ngn_per_kg"],
            "unit": "NGN/kg", "last_known_date": p["price_date"], "currency": "NGN", "price_only": True,
            "form": entry["form"], "price_date": p["price_date"], "source": p["source"],
            "price_type": p["price_type"], "is_farm_gate": p["is_farm_gate"], "price_label": p["label"],
        })
    return rows


def load_latest_export_prices():
    files = sorted(glob.glob(os.path.join(INTEL_DIR, "export_prices_*.json")))
    if not files:
        raise HTTPException(status_code=404, detail="No export prices yet - they are built by the daily pipeline.")
    with open(files[-1], encoding="utf-8") as f:
        return json.load(f)


EXPORT_META = ["as_of", "unit", "about", "fx", "freight", "eu_min_tonnes", "max_age_months", "sources"]


@app.get("/export-prices", tags=["Export prices"])
def export_prices(region: Optional[str] = Query(None, description="EU or West Africa")):
    """
    What buyers outside Nigeria pay: the EU's import price for Nigerian
    sesame, cocoa, cashew kernels, ginger and soybeans (Eurostat, landed at
    the EU border, ~10 weeks late) and neighbouring West African market
    prices (FAO: Niger, Cameroon, Benin, Togo, Chad). Per destination: the
    price in its own currency and in naira, the gap to today's Nigerian
    national price, and the cheapest of the 12 zone states to send it from.
    Prices of what Nigeria prohibits exporting (maize, beans, rice) are
    listed with export_allowed false and never compared. Per-state detail
    and 24 months' history: /export-prices/{commodity}. Built every morning
    by pipeline/20_export_prices.py.
    """
    rep = load_latest_export_prices()
    out = {}
    for c, e in rep["commodities"].items():
        dests = [{k: v for k, v in d.items() if k not in ("by_state", "history")}
                 for d in e["destinations"] if not region or d["region"].lower() == region.strip().lower()]
        if dests:
            out[c] = {**{k: v for k, v in e.items() if k != "destinations"}, "destinations": dests}
    return {**{k: rep.get(k) for k in EXPORT_META}, "commodities": out}


@app.get("/export-prices/{commodity}", tags=["Export prices"])
def export_price(commodity: str,
                 state: Optional[str] = Query(None, description="Only this zone state's row, e.g. Kano")):
    """
    One commodity's prices abroad (see /export-prices), each with 24 months'
    history and, where it is compared, every zone state's cost to get it
    there: buy price in the state (measured, estimated or an Agrolinking
    field quote - buy_price_basis says which), estimated road freight to the
    port or border, cost at the exit, and the room left before export
    charges, sea freight or border costs and margin.
    """
    rep = load_latest_export_prices()
    key, entry = find_commodity(rep.get("commodities", {}), commodity)
    if not key:
        raise HTTPException(status_code=404,
                            detail=f"No export prices for '{commodity}'. Available: {sorted(rep.get('commodities', {}))}")
    if state:
        s = normalise(state)
        entry = {**entry, "destinations": [{**d, "by_state": [r for r in d["by_state"] if normalise(r["state"]) == s]}
                                           for d in entry["destinations"]]}
    return {**{k: rep.get(k) for k in EXPORT_META}, "commodity": key, **entry}


@app.get("/checks", tags=["Accuracy"])
def accuracy_checks(
    status: Optional[str] = Query(None, description="Only commodities with this status: ok, check or problem"),
):
    """
    Today's accuracy checks for every commodity (pipeline/data_checks.py).

    Each commodity has an overall status - ok (fine), check (a person should
    look) or problem (likely wrong) - and the checks behind it: unit errors,
    one-off spikes, sources that disagree, shop prices in a wholesale series,
    data age, filled-in share, forecast start and sanity, tested and live
    accuracy, and today's price cross-check.
    """
    try:
        with open(os.path.join(BASE_DIR, "outputs", "logs", "data_checks.json")) as f:
            rep = json.load(f)
    except Exception:
        raise HTTPException(status_code=404, detail="No checks yet - they run with the daily pipeline.")
    if status:
        rep["commodities"] = {c: e for c, e in rep.get("commodities", {}).items()
                              if e.get("status", "").lower() == status.lower()}
    return rep


@app.get("/crosscheck", tags=["Accuracy"])
def price_crosscheck(
    status: Optional[str] = Query(None, description="Only this status, e.g. disagree"),
):
    """
    Daily check of our prices against independent web prices.

    Everything is priced at wholesale (NGN per tonne; Eggs per crate). For each
    commodity: our latest real price (source, date, and whether it is
    wholesale, a wholesale equivalent, or a shop price), the wholesale and
    exchange prices found on the web in the last two weeks (one per website),
    and a status - agree (within 15%), check (15-30%), disagree (over 30%),
    no web price, or our price is old. Built by pipeline/16_cross_check.py.
    """
    try:
        with open(os.path.join(BASE_DIR, "outputs", "logs", "price_crosscheck.json")) as f:
            rep = json.load(f)
    except Exception:
        raise HTTPException(status_code=404, detail="No cross-check yet - it runs with the daily pipeline.")
    if status:
        rep["commodities"] = {c: e for c, e in rep.get("commodities", {}).items()
                              if e.get("status", "").lower() == status.lower()}
    return rep


@app.get("/accuracy", tags=["Accuracy"])
def forecast_accuracy(
    commodity: Optional[str] = Query(None, description="One commodity, e.g. Rice (local). Omit for all."),
):
    """
    Measured forecast accuracy against REAL market prices (Agricome / WFP).

    - backtest: the current forecasting method replayed over the last two
      years of real prices (pipeline/13_select_forecaster.py), per horizon.
    - live: the forecasts actually published each day, scored against the
      real price that later arrived (pipeline/15_track_accuracy.py), split by
      method ("ensemble" = the old ML ensemble, "champion" = the current one),
      with in_range_pct = how often the real price fell inside the shown range.
    - fair_test: weekly audit (scripts/research/forecast_audit.py) replaying
      history the way forecasts are used - method chosen only from results
      known at the time, started from the last real price. Lower than
      backtest; the honest figure to quote.

    accuracy = 100 minus mean absolute percentage error. Use these instead of
    the per-day validation error, which only compares today's price.
    """
    base = os.path.join(BASE_DIR, "outputs", "backtest")

    def load(name):
        try:
            with open(os.path.join(base, name)) as f:
                return json.load(f)
        except Exception:
            return {}

    live, backtest = load("live_accuracy.json"), load("model_selection.json")
    audit = load("forecast_audit.json")
    if commodity:
        key = next((c for c in COMMODITIES if c.lower() == commodity.lower()), None)
        if not key:
            raise HTTPException(status_code=404,
                                detail=f"Commodity '{commodity}' not found. Available: {COMMODITIES}")
        names = [key]
    else:
        names = COMMODITIES

    out = {}
    for c in names:
        b = backtest.get(c, {})
        out[c] = {
            "method": b.get("method"),
            "backtest": {
                "1_week":   b.get("accuracy_1w"),
                "1_month":  b.get("accuracy_4w"),  "2_months": b.get("accuracy_8w"),
                "3_months": b.get("accuracy_13w"), "6_months": b.get("accuracy_26w"),
                # the bar to beat: today's price, held
                "price_holds_1_week": b.get("naive_accuracy_1w"), "price_holds_1_month": b.get("naive_accuracy_4w"),
                "test_points": b.get("n_4w"), "test_points_1_week": b.get("n_1w"), "updated": b.get("updated"),
            },
            "live": (live.get("by_commodity") or {}).get(c),
            "fair_test": fair_test((audit.get("commodities") or {}).get(c)),
        }
    return {
        "accuracy_definition": "100 minus mean absolute percentage error, against real prices (Agricome, WFP, FEWS NET, AFEX, field data). "
                               "Tests start each forecast only from prices that had reached us by its date: WFP arrives ~4 weeks late, "
                               "FEWS NET ~6, Agricome ~2 (pasted by hand).",
        "backtest_updated": next((v.get("updated") for v in backtest.values() if isinstance(v, dict)), None),
        "live_updated": live.get("updated"),
        "live_overall": live.get("overall"),
        "fair_test_updated": audit.get("updated"),
        "fair_test_summary": audit.get("summary"),
        "commodities": out,
    }


def fair_test(a):
    """One commodity's weekly fair-audit result, in /accuracy's horizon names."""
    if not a:
        return None
    h = a.get("horizons") or {}
    pick = lambda w, k: (h.get(w) or {}).get(k)
    return {"1_week": pick("1w", "accuracy_pct"),
            "1_month": pick("4w", "accuracy_pct"), "2_months": pick("8w", "accuracy_pct"),
            "3_months": pick("13w", "accuracy_pct"), "6_months": pick("26w", "accuracy_pct"),
            "price_holds_1_week": pick("1w", "naive_accuracy_pct"),
            "price_holds_1_month": pick("4w", "naive_accuracy_pct"),
            "in_range_pct_1_week": pick("1w", "range_coverage_pct"),
            "in_range_pct_1_month": pick("4w", "range_coverage_pct"),
            "test_points_1_month": pick("4w", "n"),
            "verdict": a.get("verdict"), "issues": a.get("issues", [])}


@app.get("/history/compare", tags=["Historical Data"])
def compare_commodities(
    commodities: str = Query(..., description="Comma-separated commodity names e.g. Rice,Maize (white)"),
    days: int = Query(90, ge=1, le=3650, description="Number of days back"),
    resolution: str = Query("weekly", description="daily or weekly"),
):
    """
    Compare historical prices for multiple commodities on the same timeline.
    Useful for correlation charts and relative performance analysis.

    Example: /history/compare?commodities=Rice,Wheat,Maize (white)&days=180
    """
    names = [c.strip() for c in commodities.split(",")]
    start = datetime.now() - timedelta(days=days)
    end   = datetime.now()

    keys = [next((c for c in COMMODITIES if c.lower() == name.lower()), None) for name in names]
    keys = [k for k in keys if k]
    df = load_master_history(commodities=keys, start=start, end=end) if keys else None

    result = {}
    for key in keys:
        sub = df[df["commodity"] == key].copy()
        sub = sub.sort_values("date")
        if resolution == "weekly":
            sub = sub.set_index("date")["price_ngn_mt"].resample("W").mean().dropna().reset_index()
            sub.columns = ["date", "price_ngn_mt"]
        prices = sub["price_ngn_mt"].tolist()
        dates  = sub["date"].dt.strftime("%Y-%m-%d").tolist()
        # Normalise to 100 at start for comparison
        base = prices[0] if prices else 1
        result[key] = {
            "series": [{"date": d, "price": round(p, 0), "indexed": round(p/base*100, 1)}
                       for d, p in zip(dates, prices)],
            "pct_change": round((prices[-1]-prices[0])/prices[0]*100, 2) if len(prices)>=2 else 0,
        }

    return {
        "from_date":    (datetime.now()-timedelta(days=days)).strftime("%Y-%m-%d"),
        "to_date":      datetime.now().strftime("%Y-%m-%d"),
        "resolution":   resolution,
        "index_note":   "indexed field = price normalised to 100 at start of period",
        "commodities":  result,
    }


# First intelligence file on real 2025 base prices (build_fpi_base.py)
FPI_SERIES_START = datetime(2026, 10, 16)


@app.get("/history/fpi", tags=["Historical Data"])
def fpi_history(days: int = Query(90, ge=1, le=3650, description="Days of FPI history")):
    """
    Historical Food Price Index series from saved intelligence files.
    Returns daily FPI values for the requested period, from FPI_SERIES_START:
    the index before 16 Oct 2026 used hand-typed base prices, so joining the
    two showed a fall from 143.6 to 100.6 that was a method change, not a
    price move (audit 12 Dec 2026, P3).
    """
    files = sorted(glob.glob(os.path.join(BASE_DIR, "outputs", "intelligence",
                                           "intelligence_*.json")))
    cutoff = datetime.now() - timedelta(days=days)
    series = []
    for f in files:
        date_str = run_date_from_file(os.path.basename(f))
        if not date_str:
            continue
        try:
            file_date = datetime.strptime(date_str, "%Y-%m-%d")
        except Exception:
            continue
        if file_date < cutoff or file_date < FPI_SERIES_START:
            continue
        try:
            with open(f) as fh:
                data = json.load(fh)
            fpi = data.get("food_price_index", {}).get("value")
            if fpi is not None:
                series.append({"date": date_str, "fpi": fpi})
        except Exception:
            continue

    return {
        "base":        "2025=100",
        "methodology": ("Weighted basket of 18 commodities against their real 2025 average prices; "
                        "weights set by hand, guided by NBS 2023/24 household spending shares"),
        "series_start": FPI_SERIES_START.strftime("%Y-%m-%d"),
        "series_note": ("Starts 16 Oct 2026, when the index moved to real 2025 base prices; "
                        "earlier values are not comparable."),
        "data_points": len(series),
        "series":      series,
        "latest":      series[-1] if series else None,
    }


@app.get("/history/{commodity}/candles", tags=["Historical Data"])
def commodity_candles(
    commodity: str,
    period: str = Query("week", description="week or month: the time each candle covers"),
    days: int = Query(365, ge=7, le=3650, description="Number of days back (default 365)"),
    state: Optional[str] = Query(None, description="One state's prices, e.g. Lagos (national x that state's price gap)"),
):
    """
    Price candles (open, high, low, close) built ONLY from observed prices:
    real partner prices, WFP's provisional month and cross-checked web prices.
    No estimate, filled-in or model price goes into a candle.

    - A period with no observed price has no candle (a gap, not a made-up one).
    - open = the previous candle's close, as on a market chart, so each candle
      shows the move from the last observed price to this period's prices
      (gap_before is true when periods with no price lie in between). The
      first candle opens at its first price. high/low = the highest/lowest of
      the open and this period's prices; n_obs says how many prices it has.
    - Each candle uses one source - the one with most prices that period -
      so two sources at different price levels can't draw a fake high or low.

    How often prices are observed differs by commodity: Agricome's crops have
    about one a week, WFP's commodities one a month, so ask period=month for
    beans, rice, meat, fish and eggs.
    """
    import pandas as pd
    key = next((c for c in COMMODITIES if c.lower() == commodity.lower()), None)
    if not key:
        raise HTTPException(status_code=404, detail=f"Commodity '{commodity}' not found. Available: {COMMODITIES}")
    if period not in ("week", "month"):
        raise HTTPException(status_code=400, detail="period must be week or month")
    factor, basis = 1.0, "national"
    if state:
        found = factor_for(state, key)
        if found is None:
            raise HTTPException(status_code=404, detail=f"State '{state}' not found. Available: {sorted(zone_defaults())}")
        factor, basis = found[0], price_basis(found[1])
        state = next(s for s in zone_defaults() if s.lower() == state.lower())
    end = datetime.now()
    sub = load_master_history(commodities=[key], start=end - timedelta(days=days), end=end)
    sub = sub[sub["data_source"].map(source_category).isin(OBSERVED) & (sub["price_ngn_mt"] > 0)]
    sub = sub.sort_values("date")
    candles = []
    if len(sub):
        sub = sub.assign(bucket=sub["date"].dt.to_period("W-SUN" if period == "week" else "M"))
        prev_close, prev_bucket = None, None
        for b, g in sub.groupby("bucket"):
            src = g["data_source"].value_counts().idxmax()
            g = g[g["data_source"] == src]
            p = g["price_ngn_mt"] * factor
            o = float(p.iloc[0]) if prev_close is None else prev_close
            cl = float(p.iloc[-1])
            candles.append({
                "period_start": str(b.start_time.date()), "period_end": str(b.end_time.date()),
                "open": round(o, 0), "high": round(max(o, float(p.max())), 0),
                "low": round(min(o, float(p.min())), 0), "close": round(cl, 0),
                "direction": "up" if cl > o else "down" if cl < o else "flat",
                "gap_before": bool(prev_bucket is not None and (b - prev_bucket).n > 1),
                "n_obs": int(len(p)), "first_date": str(g["date"].iloc[0].date()),
                "last_date": str(g["date"].iloc[-1].date()),
                "source": SOURCE_DISPLAY.get(src) or SOURCE_INFO.get(src, {}).get("name", src),
                "kind": source_category(src),
                "change_pct": round((cl / o - 1) * 100, 2) if o else None,
            })
            prev_close, prev_bucket = cl, b
    return {
        "commodity": key, "location": state or "National", "price_basis": basis,
        "price_basis_note": PRICE_BASIS_NOTE[basis], "period": period, "currency": "NGN", "unit": "NGN/MT",
        "candles_count": len(candles),
        "periods_without_prices_note": "Periods with no observed price have no candle.",
        "candles": candles,
    }


# Must come after /history/compare and /history/fpi (see commodity_history)
app.get("/history/{commodity}", tags=["Historical Data"])(commodity_history)


# ── Price Alerts CRUD ──────────────────────────────────────────────────────

@app.get("/alerts/saved", tags=["Price Alerts"])
def get_saved_alerts(email: str = Depends(get_current_user_email)):
    """List the logged-in user's saved price threshold alerts. Requires a Google login (Authorization: Bearer <token>)."""
    try:
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
            if not row:
                return {"count": 0, "alerts": []}
            cur.execute("""
                SELECT a.alert_id, c.name, a.condition, a.threshold, a.label, a.active,
                       a.created_at, a.last_checked_at, a.triggered_at, a.triggered_price
                FROM alerts a
                JOIN commodities c ON c.commodity_id = a.commodity_id
                WHERE a.user_id = %s
                ORDER BY a.created_at DESC
            """, (row[0],))
            alerts = [_serialize_alert(r) for r in cur.fetchall()]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Could not load alerts: {e}")
    return {"count": len(alerts), "alerts": alerts}


@app.post("/alerts/saved", tags=["Price Alerts"])
@_strict_rate_limit("20/minute")
def create_alert(
    request: Request,
    commodity:       str   = Query(..., description="Commodity name e.g. Rice"),
    threshold_price: float = Query(..., gt=0, le=1e12, description="Alert price in NGN/MT"),
    direction:       str   = Query(..., description="above or below"),
    label:           Optional[str] = Query(None, description="Custom label for this alert"),
    email: str = Depends(get_current_user_email),
):
    """
    Create a new price threshold alert for the logged-in user.
    Alert triggers when commodity price crosses the threshold in the specified direction.

    direction: 'above' = alert when price rises above threshold
               'below' = alert when price falls below threshold

    Requires a Google login (Authorization: Bearer <token>). Actual WhatsApp/
    email delivery requires Twilio/SendGrid integration — not built yet.
    """
    if direction not in ["above", "below"]:
        raise HTTPException(status_code=400, detail="direction must be 'above' or 'below'")

    try:
        with db.get_conn() as conn, conn.cursor() as cur:
            commodity_id, key = _resolve_commodity_id(cur, commodity)
            if commodity_id is None:
                raise HTTPException(status_code=404, detail=f"Commodity '{commodity}' not found.")

            user_id = _get_or_create_user(email)
            final_label = label or f"{key} {direction} N{threshold_price:,.0f}"

            cur.execute("""
                INSERT INTO alerts (user_id, commodity_id, condition, threshold, label)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING alert_id, created_at
            """, (user_id, commodity_id, direction, threshold_price, final_label))
            alert_id, created_at = cur.fetchone()
            conn.commit()

            current_price = _latest_national_price(cur, commodity_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Could not create alert: {e}")

    return {
        "message": "Alert created successfully.",
        "alert": {
            "id": alert_id, "commodity": key, "direction": direction,
            "threshold_price": threshold_price, "label": final_label,
            "created_at": created_at.isoformat(), "active": True,
            "current_price_at_creation": current_price,
        },
        "note": "Use GET /alerts/check to check your alerts against current prices. "
                "Actual push notifications require WhatsApp Business API or email integration.",
    }


@app.delete("/alerts/saved/{alert_id}", tags=["Price Alerts"])
@_strict_rate_limit("20/minute")
def delete_alert(request: Request, alert_id: int, email: str = Depends(get_current_user_email)):
    """Delete one of the logged-in user's saved price alerts by ID. Requires a Google login."""
    try:
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
            # Same 404 whether the alert doesn't exist or belongs to someone
            # else — never reveal that an ID is real but owned by another user.
            if not row:
                raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found.")
            cur.execute(
                "DELETE FROM alerts WHERE alert_id = %s AND user_id = %s RETURNING alert_id",
                (alert_id, row[0]),
            )
            deleted = cur.fetchone()
            conn.commit()
            if not deleted:
                raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Could not delete alert: {e}")
    return {"message": f"Alert {alert_id} deleted."}


@app.get("/alerts/check", tags=["Price Alerts"])
def check_alerts(email: str = Depends(get_current_user_email)):
    """
    Check the logged-in user's alerts against current prices and mark any
    that have crossed their threshold as triggered. Requires a Google login.

    Scoped to the caller's own alerts, not a global check — a true
    background job that checks everyone's alerts and actually sends
    notifications belongs in a server-side script reading Postgres
    directly (not a public endpoint returning other people's alert data),
    once Twilio/SendGrid delivery is built.
    """
    try:
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
            if not row:
                return {"triggered": [], "checked": 0, "message": "No saved alerts to check."}
            user_id = row[0]

            cur.execute("""
                SELECT a.alert_id, c.commodity_id, c.name, a.condition, a.threshold, a.label
                FROM alerts a
                JOIN commodities c ON c.commodity_id = a.commodity_id
                WHERE a.user_id = %s AND a.active = TRUE AND a.triggered_at IS NULL
            """, (user_id,))
            active_alerts = cur.fetchall()

            if not active_alerts:
                return {"triggered": [], "checked": 0, "message": "No saved alerts to check."}

            now = datetime.now()
            triggered = []
            for alert_id, commodity_id, commodity_name, direction, threshold, label in active_alerts:
                threshold = float(threshold)
                current_price = _latest_national_price(cur, commodity_id)
                is_triggered = (
                    (direction == "above" and current_price >= threshold) or
                    (direction == "below" and current_price <= threshold)
                )
                if is_triggered:
                    cur.execute("""
                        UPDATE alerts SET last_checked_at = %s, triggered_at = %s, triggered_price = %s
                        WHERE alert_id = %s
                    """, (now, now, current_price, alert_id))
                    triggered.append({
                        "id": alert_id, "commodity": commodity_name, "direction": direction,
                        "threshold_price": threshold, "label": label,
                        "triggered_price": current_price,
                        "message": (
                            f"{commodity_name} is now N{current_price:,.0f}/MT — "
                            f"{'above' if direction == 'above' else 'below'} "
                            f"your threshold of N{threshold:,.0f}/MT."
                        ),
                        "pct_from_threshold": round((current_price - threshold) / threshold * 100, 2),
                    })
                else:
                    cur.execute("UPDATE alerts SET last_checked_at = %s WHERE alert_id = %s", (now, alert_id))
            conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Could not check alerts: {e}")

    return {
        "checked":         len(active_alerts),
        "triggered":       triggered,
        "triggered_count": len(triggered),
        "checked_at":      now.isoformat(),
        "note": "To enable push notifications, integrate Twilio (WhatsApp) "
                "or SendGrid (email) with the triggered alerts list above.",
    }


# ── Meta / platform stats ──────────────────────────────────────────────────

def measured_accuracy():
    """Mean 1-week and 1-month accuracy on real prices, how many commodities reach 95%,
    and the same for "price holds" - the bar a forecast has to beat."""
    try:
        with open(os.path.join(BASE_DIR, "outputs", "backtest", "model_selection.json")) as f:
            sel = json.load(f)
    except Exception:
        sel = {}
    vals = lambda k: [v[k] for v in sel.values() if isinstance(v, dict) and v.get(k) is not None]
    mean = lambda a: round(sum(a) / len(a), 1) if a else None
    acc, acc1 = vals("accuracy_4w"), vals("accuracy_1w")
    return {
        "mean_1_month_pct":       mean(acc),
        "mean_1_month_error_pct": round(100 - sum(acc) / len(acc), 1) if acc else None,
        "at_95": sum(a >= 95 for a in acc), "measured": len(acc),
        "at_95_label": f"{sum(a >= 95 for a in acc)}/{len(acc)}" if acc else None,
        "mean_1_week_pct":        mean(acc1),
        "at_95_1_week_label":     f"{sum(a >= 95 for a in acc1)}/{len(acc1)}" if acc1 else None,
        "price_holds_1_month_pct": mean(vals("naive_accuracy_4w")),
        "price_holds_1_week_pct":  mean(vals("naive_accuracy_1w")),
        "commodities_total":      len(COMMODITIES),
    }


# Where our REAL prices come from, counted from the data itself so the
# dashboard's "N markets · N sources" can't drift from the truth. (This used to
# be a hand-written list naming feeds we never ingested - NGX/LCFE, Market
# Naija TV, FMARD/NAFDAC were only where a few one-off backup prices came from.)
SOURCE_INFO = {
    "Agricome":            {"name": "Agricome Africa", "type": "Weekly wholesale prices (Threads posts)",
                            "url": "threads.net/@agricomeafrica"},
    "WFP":                 {"name": "WFP Nigeria Food Price Monitor", "type": "Monthly market survey (published ~4 weeks late)",
                            "url": "data.humdata.org/dataset/wfp-food-prices-for-nigeria"},
    "Web_search":          {"name": "Web price search", "type": "Named, dated wholesale prices found online twice a day, checked before use"},
    "AFEX":                {"name": "AFEX Commodities Exchange (via Mansa Markets)", "type": "Daily exchange prices",
                            "url": "mansamarkets.com/commodities"},
    "FEWS_NET":            {"name": "FEWS NET market monitor (via FAO)", "type": "Weekly wholesale prices, named markets",
                            "url": "fpma.fao.org"},
    "Agrolinking_primary": {"name": "Agrolinking field collection", "type": "Field price collection"},
}
ACTIVE_SOURCE_DAYS = 90
_meta_cache = {"key": None, "value": None}


def _real_data_summary():
    """Sources, markets and data points behind our real prices; cached until the files change."""
    import pandas as pd
    wfp_path = os.path.join(BASE_DIR, "data", "raw", "wfp_food_prices_nga.csv")
    fao_path = os.path.join(BASE_DIR, "data", "raw", "fao_fpma_prices.csv")
    key = tuple(os.path.getmtime(p) if os.path.exists(p) else 0 for p in (MASTER_PATH, wfp_path, fao_path))
    if _meta_cache["key"] == key:
        return _meta_cache["value"]
    df = pd.read_csv(MASTER_PATH, parse_dates=["date"], usecols=["commodity", "date", "data_source"])
    df["data_source"] = df["data_source"].replace({"WFP_provisional": "WFP"})   # same feed
    real = df[df["data_source"].isin(SOURCE_INFO)]
    today = pd.Timestamp(datetime.now().date())
    sources = []
    for src, info in SOURCE_INFO.items():
        sub = real[real["data_source"] == src]
        if sub.empty:
            continue
        last = sub["date"].max()
        recent = sub[sub["date"] >= today - pd.Timedelta(days=365)]
        sources.append({**info,
                        "commodities": sorted(recent["commodity"].unique().tolist()),
                        "latest_price_date": last.strftime("%Y-%m-%d"),
                        "active": bool((today - last).days <= ACTIVE_SOURCE_DAYS)})
    markets, states = set(), []
    try:
        w = pd.read_csv(wfp_path, usecols=["date", "admin1", "market"], low_memory=False)
        w = w[w["date"].astype(str).str[:1].str.isdigit()]
        w["date"] = pd.to_datetime(w["date"])
        w = w[w["date"] >= w["date"].max() - pd.Timedelta(days=120)]
        markets, states = set(w["market"].dropna()), sorted(w["admin1"].dropna().unique())
    except Exception as e:
        logger.warning(f"meta: could not read WFP markets: {e}")
    try:   # FEWS NET wholesale markets reporting in the last 120 days
        f = pd.read_csv(os.path.join(BASE_DIR, "data", "raw", "fao_fpma_prices.csv"),
                        usecols=["date", "market", "price_type"], parse_dates=["date"])
        f = f[(f["price_type"] == "wholesale") & (f["date"] >= today - pd.Timedelta(days=120))]
        markets |= set(f["market"].dropna())
    except Exception as e:
        logger.warning(f"meta: could not read FEWS NET markets: {e}")
    value = {
        "sources": sources,
        "active_sources": sum(s["active"] for s in sources),
        "wfp_markets": len(markets), "wfp_states": states,
        "real_price_points": int(len(real)),
        "first_real_year": int(real["date"].min().year) if len(real) else None,
    }
    _meta_cache.update(key=key, value=value)
    return value


@app.get("/meta", tags=["Info"])
def platform_meta():
    """
    Platform metadata - data sources, market counts, update frequency, accuracy.
    Counted from the data the platform actually holds, so it stays true.
    Use this for credibility stats in the sidebar and footer.
    """
    # Count actual intelligence files to get platform age
    intel_files = glob.glob(os.path.join(BASE_DIR, "outputs", "intelligence", "*.json"))
    val_files   = glob.glob(os.path.join(BASE_DIR, "outputs", "forecasts", "validated", "*.json"))
    real = _real_data_summary()
    acc = measured_accuracy()

    return {
        "platform":          "Agrolinking Commodity Intelligence",
        "version":           "2.1.0",
        "commodities_tracked": len(COMMODITIES),
        "forecast_horizons":  6,
        "zones":             6,
        "states":            12,
        "data_sources": {
            # Sources that delivered a real price in the last 90 days.
            "total_sources":    real["active_sources"],
            "sources":          real["sources"],
            # Markets with a WFP or FEWS NET price in the last 4 months
            # (Agricome, AFEX and web prices are national or name their own).
            "total_markets_monitored": real["wfp_markets"],
            "wfp_states":              real["wfp_states"],
            "data_points_total":       f"{real['real_price_points']:,} real prices",
            "historical_depth":        f"{real['first_real_year']} to present" if real["first_real_year"] else None,
            "price_basis":             "Wholesale, NGN per tonne (Eggs: per crate). Meat, fish and eggs are shop "
                                       "prices until a wholesale source is available.",
        },
        "update_frequency": {
            "prices":       "Daily at about 05:30 Lagos time; web price search twice a day",
            "models":       "Forecast method re-chosen daily from its accuracy on real prices",
            "validation":   "Daily check of our prices against independent web prices (/crosscheck)",
        },
        "accuracy": {
            "definition":            "100 minus mean absolute % error of 1-week- and 1-month-ahead forecasts, "
                                     "tested on real partner, exchange and market-monitor prices; each test forecast "
                                     "starts only from prices that had reached us by then (details: /accuracy)",
            "mean_1_month_pct":      acc["mean_1_month_pct"],
            "commodities_at_95_pct": acc["at_95_label"],
            "mean_1_week_pct":       acc["mean_1_week_pct"],
            "commodities_at_95_pct_1_week": acc["at_95_1_week_label"],
            "price_holds_1_month_pct": acc["price_holds_1_month_pct"],
            "price_holds_1_week_pct":  acc["price_holds_1_week_pct"],
            "commodities_measured":  f"{acc['measured']} of {acc['commodities_total']}",
        },
        "pipeline_runs": {
            "intelligence_files": len(intel_files),
            "validated_forecasts": len(val_files),
        },
        "shortage_surplus_methodology": {
            "price_signal":  (
                "0-100. Latest real price vs the average of real prices in the last 3 months. "
                "50 = at the average; higher = below it (surplus), lower = above it (shortage). "
                "Formula: 50 - ((latest_real / average_3m - 1) * 200), clamped 0-100."
            ),
            "season_signal": (
                "0-100. From the Agrolinking crop calendar (main harvest months): 80 in a harvest "
                "month, 20 in the lean months (June-August) before it, 50 otherwise and for "
                "livestock, imported rice and wheat."
            ),
            "trend_signal":  (
                "0-100. Change in real prices over about 4 weeks. 50 = flat; higher = falling "
                "(surplus signal), lower = rising (shortage signal). "
                "Formula: 50 - (change_pct * 5), clamped 0-100."
            ),
            "composite_score": (
                "Weighted average: price_signal*0.40 + season_signal*0.30 + trend_signal*0.30. "
                "0=severe shortage, 50=balanced, 100=strong surplus. Commodities without a real "
                "price in the last 45 days are not scored."
            ),
        },
        "food_price_index_methodology": {
            "base_period":    "2025 average of real prices = 100",
            "basket":         ("18 commodities, mostly wholesale prices (beef, goat, dried fish and eggs "
                               "are shop prices); weights set by hand, guided by NBS 2023/24 household "
                               "spending shares"),
            "history_starts": "2026-10-16 (move to real 2025 base prices)",
            "endpoint":       "/index/food",
            "history":        "/history/fpi",
            "top_weights": {
                "Maize (white)":  "12%",
                "Meat (beef)":    "10%",
                "Maize (yellow)": "8%",
                "Rice (local)":   "7%",
                "Rice (foreign)": "7%",
                "Beans (white)":  "7%",
                "Wheat":          "7%",
            }
        }
    }



@app.get("/factors", tags=["Forecasts"])
def forecast_factor_drivers(
    commodity: Optional[str] = Query(None, description="Filter by commodity e.g. Rice")
):
    """
    DEPRECATED - use /drivers (real data, measured effects only, sources and
    dates on every reading). Kept, in the same shape, for existing frontend
    calls; fixed 12 Dec 2026 (audit P9): the season now comes from the crop
    calendar, fuel is the petrol price (there has been no separate diesel
    price since Jan 2023), only export crops are called export commodities,
    and the policy notes say they date from July 2026.

    Forecast factor drivers per commodity.
    Each factor rated High / Mid / Low with a direction signal.

    Factors:
      - rainfall_season:   Seasonal rainfall and harvest calendar position
      - fuel_transport:    Fuel price impact on haulage and transport costs
      - fx_import_parity:  NGN/USD exchange rate impact on import-dependent commodities
      - harvest_supply:    Current harvest cycle supply availability
      - policy_tariffs:    Known Nigerian trade policy and tariff impacts

    Rating scale:
      High = strong upward price pressure
      Mid  = moderate or neutral impact
      Low  = downward price pressure or minimal impact
    """
    from datetime import datetime
    import pandas as pd

    run_date = datetime.now()
    current_month = run_date.month
    months = {1:"Jan",2:"Feb",3:"Mar",4:"Apr",5:"May",6:"Jun",
              7:"Jul",8:"Aug",9:"Sep",10:"Oct",11:"Nov",12:"Dec"}

    # ── Load intelligence for shortage/surplus scores ─────────────────────
    try:
        intel, _ = load_latest_intelligence()
        shortage_scores = intel.get("shortage_surplus", {}).get("per_commodity", {})
    except Exception:
        shortage_scores = {}

    # ── Factor 2: Fuel price signal ───────────────────────────────────────
    fuel_signal = "Mid"
    fuel_note   = "No fuel price data"
    fuel_pct    = 0.0
    try:
        fuel_path = os.path.join(BASE_DIR, "data", "external", "fuel_prices.csv")
        if os.path.exists(fuel_path):
            fuel_df = pd.read_csv(fuel_path, parse_dates=["date"])
            fuel_df = fuel_df.sort_values("date")
            # Auto-detect column name
            # Petrol: the diesel column has copied petrol since Jan 2023 (no WFP diesel)
            price_col = next(
                (c for c in ["fuel_petrol_ngn_litre","fuel_diesel_ngn_litre","price","fuel_price"]
                 if c in fuel_df.columns), fuel_df.columns[1]
            )
            latest_fuel = fuel_df[price_col].iloc[-1]
            avg_3m_fuel = fuel_df[price_col].tail(13).mean()
            fuel_pct    = (latest_fuel - avg_3m_fuel) / avg_3m_fuel * 100
            if fuel_pct > 10:
                fuel_signal = "High"
                fuel_note   = f"Petrol {fuel_pct:+.1f}% vs 3-month avg — transport costs elevated"
            elif fuel_pct < -5:
                fuel_signal = "Low"
                fuel_note   = f"Petrol {fuel_pct:+.1f}% vs 3-month avg — transport costs easing"
            else:
                fuel_signal = "Mid"
                fuel_note   = f"Petrol {fuel_pct:+.1f}% vs 3-month avg — transport costs about steady"
    except Exception:
        pass

    # ── Factor 3: FX / Import parity signal ──────────────────────────────
    fx_signal = "Mid"
    fx_note   = "NGN/USD stable"
    fx_pct    = 0.0
    try:
        fx_path = os.path.join(BASE_DIR, "data", "external", "fx_rates.csv")
        if os.path.exists(fx_path):
            fx_df = pd.read_csv(fx_path, parse_dates=["date"])
            fx_df = fx_df.sort_values("date")
            # Higher NGN/USD = weaker naira = more expensive imports.
            # The column is fx_rate_usd_ngn (weekly). It used to look for
            # "usd_ngn", find nothing and compare a default of 1,600 with the
            # real average - showing "NGN weakened +19.6%" when the rate had
            # barely moved (Nov 2026). No default now: a missing column leaves
            # the signal at "stable" via the except below.
            rates     = fx_df["fx_rate_usd_ngn"].dropna()
            latest_fx = rates.iloc[-1]
            avg_fx    = rates.tail(13).mean()      # ~3 months of weekly rates
            fx_pct    = (latest_fx - avg_fx) / avg_fx * 100
            if fx_pct > 5:
                fx_signal = "High"
                fx_note   = f"NGN weakened {fx_pct:+.1f}% — imports more expensive"
            elif fx_pct < -5:
                fx_signal = "Low"
                fx_note   = f"NGN strengthened {fx_pct:+.1f}% — import pressure easing"
            else:
                fx_signal = "Mid"
                fx_note   = f"NGN/USD relatively stable ({fx_pct:+.1f}%)"
    except Exception:
        pass

    # ── Season: the crop calendar, as the shortage/surplus score uses ─────
    def season_score_of(comm):
        months_h = HARVEST_MONTHS.get(comm)
        if not months_h:
            return 50
        return 80 if current_month in months_h else 20 if current_month in LEAN_MONTHS else 50

    try:
        groups = {c: e.get("group") for c, e in load_latest_drivers().get("commodities", {}).items()}
    except Exception:
        groups = {}

    # ── Policy signals (rule-based, July 2026) ────────────────────────────
    POLICY_SIGNALS = {
        "Rice (local)":  ("Mid",  "Import restrictions on foreign rice support local rice demand; paddy supply drives price"),
        "Rice (foreign)":("High", "Import levy active — 50% tariff on imported rice; FX sensitive"),
        "Wheat":         ("High", "Import-dependent — FX and tariff sensitive"),
        "Maize (white)": ("Mid",  "Export restrictions in place to protect domestic supply"),
        "Maize (yellow)":("Mid",  "Export restrictions in place to protect domestic supply"),
        "Cocoa":         ("Mid",  "Export levy 1.5% — minimal impact on domestic prices"),
        "Sesame":        ("Low",  "Free trade — minimal policy intervention"),
        "Hibiscus":      ("Low",  "Free trade — minimal policy intervention"),
        "Ginger":        ("Mid",  "Export-grade subject to NAFDAC quality certification costs"),
        "Soybeans":      ("Mid",  "Export duty applies — domestic supply generally protected"),
        "Cashew Nuts":   ("Mid",  "Raw cashew export levy incentivises local processing"),
        "Sorghum":       ("Low",  "Minimal trade policy — primarily domestic crop"),
        "Beans (white)": ("Low",  "Minimal policy intervention — subsistence crop"),
        "Beans (red)":   ("Low",  "Minimal policy intervention — subsistence crop"),
        "Meat (beef)":   ("Mid",  "Live cattle import restrictions protect local producers"),
        "Meat (goat)":   ("Low",  "Minimal trade policy — domestic supply dominant"),
        "Fish (dried)":  ("High", "Import ban on frozen fish — stockfish import duty 20%"),
        "Eggs":          ("Low",  "Minimal policy intervention — domestic poultry sector"),
    }

    # ── FX sensitivity (which commodities are most import-dependent) ──────
    FX_SENSITIVE = {
        "Wheat": True, "Rice (foreign)": True, "Rice (local)": False,
        "Fish (dried)": True,
        "Cocoa": False, "Sesame": False, "Ginger": False,
    }

    # ── Build per-commodity factor drivers ────────────────────────────────
    COMMODITIES_LIST = list(COMMODITIES)

    def get_rating(score_or_pct, high_threshold, low_threshold, invert=False):
        """Convert a numeric score to High/Mid/Low rating."""
        if invert:
            if score_or_pct < low_threshold:   return "High"
            if score_or_pct > high_threshold:  return "Low"
            return "Mid"
        else:
            if score_or_pct > high_threshold:  return "High"
            if score_or_pct < low_threshold:   return "Low"
            return "Mid"

    result = {}
    for comm in COMMODITIES_LIST:
        # Factor 1: Rainfall & Season
        season_score = season_score_of(comm)
        if comm not in HARVEST_MONTHS:
            rain_rating = "Mid"
            rain_note   = "No crop season used for this commodity"
        elif season_score < 35:
            rain_rating = "High"
            rain_note   = f"Lean months ({months[current_month]}) before the harvest — stocks run low"
        elif season_score > 65:
            rain_rating = "Low"
            rain_note   = f"Main harvest month ({months[current_month]}) — more of the crop reaches markets"
        else:
            rain_rating = "Mid"
            rain_note   = f"Between harvest and lean season ({months[current_month]})"

        # Factor 2: Fuel (same for all, transport cost is universal)
        comm_fuel_signal = fuel_signal
        comm_fuel_note   = fuel_note

        # Factor 3: FX — amplified for import-dependent commodities
        if FX_SENSITIVE.get(comm, False):
            comm_fx_signal = fx_signal
            if fx_signal == "High":
                comm_fx_note = f"Import-dependent — {fx_note}"
            elif fx_signal == "Low":
                comm_fx_note = f"Import cost reducing — {fx_note}"
            else:
                comm_fx_note = f"Import parity stable — {fx_note}"
        elif groups.get(comm) == "export crop":
            # Sold abroad in dollars: a weaker naira raises the local price
            if fx_pct > 5:
                comm_fx_signal = "High"
                comm_fx_note   = f"Export crop — {fx_note}: dollar sales are worth more in naira"
            elif fx_pct < -5:
                comm_fx_signal = "Low"
                comm_fx_note   = f"Export crop — {fx_note}: dollar sales are worth less in naira"
            else:
                comm_fx_signal = "Mid"
                comm_fx_note   = f"Export crop — {fx_note}"
        else:
            # Maize, beans, sorghum, local rice, livestock, eggs: grown and sold
            # at home. They used to be called "Export commodity" (audit P9).
            comm_fx_signal = "Low"
            comm_fx_note   = "Domestic commodity — the exchange rate acts only indirectly (inputs, fuel)"

        # Factor 4: Harvest Supply from shortage_surplus scores
        supply_data   = shortage_scores.get(comm, {})
        supply_score  = supply_data.get("score", 50)
        supply_label  = supply_data.get("label", "Not scored")
        if not supply_data:
            supply_rating = "Mid"
            supply_note   = "Not scored: no real price in the last 45 days"
        elif supply_score < 35:
            supply_rating = "High"
            supply_note   = f"Tight supply ({supply_label}, score={supply_score:.0f}) — upward price pressure"
        elif supply_score > 65:
            supply_rating = "Low"
            supply_note   = f"Good supply ({supply_label}, score={supply_score:.0f}) — price support limited"
        else:
            supply_rating = "Mid"
            supply_note   = f"Balanced supply ({supply_label}, score={supply_score:.0f})"

        # Factor 5: Policy & Tariffs
        policy_rating, policy_note = POLICY_SIGNALS.get(comm, ("Low", "Minimal policy impact"))
        policy_note = f"{policy_note} (as typed July 2026; not reviewed since)"

        # Overall pressure score (how many factors are High)
        ratings = [rain_rating, comm_fuel_signal, comm_fx_signal, supply_rating, policy_rating]
        high_count = ratings.count("High")
        low_count  = ratings.count("Low")
        if high_count >= 3:
            overall = "Bullish"
            overall_note = "Multiple factors pointing to price increases"
        elif low_count >= 3:
            overall = "Bearish"
            overall_note = "Multiple factors pointing to price decreases"
        elif high_count >= 2:
            overall = "Mildly Bullish"
            overall_note = "More upward than downward pressure"
        elif low_count >= 2:
            overall = "Mildly Bearish"
            overall_note = "More downward than upward pressure"
        else:
            overall = "Neutral"
            overall_note = "Balanced factors — no strong directional pressure"

        result[comm] = {
            "overall_pressure": overall,
            "overall_note":     overall_note,
            "factors": {
                "rainfall_season": {
                    "rating":         rain_rating,
                    "note":           rain_note,
                    "season_score":   season_score,
                    "current_month":  months[current_month],
                },
                "fuel_transport": {
                    "rating":         comm_fuel_signal,
                    "note":           comm_fuel_note,
                    "fuel_pct_vs_avg": round(fuel_pct, 2),
                },
                "fx_import_parity": {
                    "rating":          comm_fx_signal,
                    "note":            comm_fx_note,
                    "import_dependent": FX_SENSITIVE.get(comm, False),
                    "fx_pct_vs_avg":   round(fx_pct, 2),
                },
                "harvest_supply": {
                    "rating":        supply_rating,
                    "note":          supply_note,
                    "supply_score":  round(supply_score, 1),
                    "supply_label":  supply_label,
                },
                "policy_tariffs": {
                    "rating": policy_rating,
                    "note":   policy_note,
                },
            }
        }

    # Filter by commodity if requested
    if commodity:
        key = next((k for k in result if normalise(k) == normalise(commodity)), None)
        if not key:
            raise HTTPException(status_code=404,
                detail=f"Commodity '{commodity}' not found. Available: {list(result.keys())}")
        return {
            "as_of":     run_date.strftime("%Y-%m-%d"),
            "deprecated": True,
            "use_instead": f"/drivers/{key}",
            "commodity": key,
            **result[key],
        }

    return {
        "as_of":       run_date.strftime("%Y-%m-%d"),
        "deprecated":  True,
        "use_instead": "/drivers",
        "methodology": {
            "rainfall_season":  "Agrolinking crop calendar (main harvest months). High=lean months, Low=harvest.",
            "fuel_transport":   "Petrol price (WFP) vs its 3-month average; no separate diesel price since Jan 2023.",
            "fx_import_parity": ("NGN/USD vs 3-month avg. Imported: weaker naira = upward pressure. Export crops: "
                                 "weaker naira = upward pressure. Domestic: indirect only."),
            "harvest_supply":   "Shortage/surplus score from real prices (/shortage-surplus).",
            "policy_tariffs":   "Rule-based notes typed in July 2026; not reviewed since.",
        },
        "rating_scale": "High=upward price pressure, Mid=neutral, Low=downward pressure",
        "commodities":  result,
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api:app", host="0.0.0.0", port=8000, reload=True)