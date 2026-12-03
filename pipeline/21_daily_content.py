"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Daily content: six ~60-second video scripts a day, one per geopolitical zone,
telling in simple English WHY prices and forecasts are moving - the story of
the factors behind each move, and what is different in each of the zone's
two forecast states.

Asked for by management (1 Dec 2026): the daily Instagram forecast video
only gives numbers; these scripts give the reasons. Script only (John, 3 Dec
2026): the content team writes articles themselves. One script per zone,
story wording without "due to", state food inflation from NBS (John, 3 Dec).

How it works:
  1. National facts from today's run: each commodity's latest real price and
     the one before (source, week), the 1-week and 1-month forecast, and the
     price-factor cards from price_drivers.py. Plus fuel, the exchange rate
     and national food inflation as "from X to Y" (WFP petrol, CBN, NBS).
  2. For each zone and its 2 states (07_zonal_forecast.py): the state's price
     and its gap to the national price (measured or estimate), whether it is
     a main growing state, its food inflation this month and last (NBS state
     CPI, fetch_nbs_state_cpi.py), and its 7-day weather (MET Norway).
  3. Two commodities per zone: the biggest moves among crops the zone grows,
     then the biggest moves overall; on a quiet day, a rotation.
  4. Claude writes each zone's script from that zone's fact sheet. Every
     number must be in the fact sheet (within rounding) or the draft is
     rejected; one retry names the bad numbers, then the template is used.
     Without ANTHROPIC_API_KEY (or if the API fails) the template is used.

Honesty rules (as price_drivers.py, agreed with John 16 Oct 2026, kept 3 Dec):
  - A factor "is pushing costs up" / "usually raises prices" is general
    knowledge; "because of" / "due to" is only said where the effect is
    MEASURED on our real prices (today: the seasonal pattern).
  - The state forecasts move by the same % as the national forecast (state
    price = national x a fixed state gap), so no script says one state is
    forecast to move differently. What differs by state is its price level,
    its food inflation, its weather and whether it grows the crop.
  - Estimates and provisional prices are named as such.

Writes outputs/content/script_<date>.md (all six zones) and content_<date>.json
(fact sheets, picks, writer, number check). Never fails the run.
Run: python pipeline/21_daily_content.py [--date YYYY-MM-DD] [--template]
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime

import pandas as pd
from loguru import logger

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, REAL_SOURCES, PROVISIONAL_SOURCES

logger.remove()
logger.add(sys.stdout, format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}", level="INFO")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORECAST_DIR = os.path.join(BASE, "outputs", "forecasts", "validated")
INTEL_DIR = os.path.join(BASE, "outputs", "intelligence")
OUT_DIR = os.path.join(BASE, "outputs", "content")
ZONAL_DIR = os.path.join(BASE, "outputs", "forecasts", "zonal")
EXT = os.path.join(BASE, "data", "external")
STATE_CPI_PATH = os.path.join(EXT, "nbs_state_cpi.csv")
ZONE_ORDER = ["North West", "North Central", "North East", "South West", "South East", "South South"]
N_PER_ZONE = 2
CPI_PUBLISH_LAG_DAYS = 45      # NBS publishes a month's CPI about the 15th of the next month

MODEL = "claude-opus-5-5"
STALE_DAYS = 45                # as data_status: older than this is not a recent real price
RETAIL_ONLY = {"Meat (beef)", "Meat (goat)", "Fish (dried)", "Eggs"}   # shop prices until a wholesale source
FACTOR_ORDER = ["season", "weather", "climate", "exchange_rate", "fuel", "inflation", "world_price"]
FACTOR_FIELDS = ["reading", "change", "vs_normal", "outlook", "why_it_matters", "price_effect",
                 "price_effect_text", "measured", "relevance", "status", "source", "as_of"]


SOURCE_NAMES = {"Agricome": "Agricome", "WFP": "WFP", "WFP_provisional": "WFP (provisional)", "AFEX": "AFEX",
                "FEWS_NET": "FEWS NET", "Agrolinking_primary": "Agrolinking field quotes", "Web_search": "web search"}


def pct(a, b):
    return None if not a or b is None else round((b / a - 1) * 100, 1)


def naira(v):
    return f"N{v:,.0f}"


# ── 1. Fact sheet ────────────────────────────────────────────────────────────

def real_history(master, commodity, upto):
    """Real prices (week-start dates) for one commodity, newest last."""
    m = master[(master["commodity"] == commodity) & master["data_source"].isin(REAL_SOURCES)
               & (master["record_type"] == "historical") & (master["date"] <= upto)]
    return m.sort_values("date")[["date", "price_ngn_mt", "data_source"]]


def commodity_facts(name, fc, master, drivers, run_date):
    f = {"commodity": name, "unit": "naira per tonne (wholesale unless noted)"}
    hist = real_history(master, name, run_date)
    if len(hist):
        last = hist.iloc[-1]
        f["latest_real_price"] = {"price_ngn_per_tonne": round(float(last.price_ngn_mt)),
                                  "price_ngn_per_kg": round(float(last.price_ngn_mt) / 1000),
                                  "week_of": last.date.strftime("%d %b %Y"),
                                  "source": SOURCE_NAMES.get(last.data_source, last.data_source),
                                  "days_old": int((run_date - last.date).days)}
        prev = hist[hist["date"] < last.date]
        if len(prev):
            p = prev.iloc[-1]
            f["previous_real_price"] = {"price_ngn_per_tonne": round(float(p.price_ngn_mt)),
                                        "week_of": p.date.strftime("%d %b %Y"),
                                        "source": SOURCE_NAMES.get(p.data_source, p.data_source)}
            f["real_change_pct"] = pct(float(p.price_ngn_mt), float(last.price_ngn_mt))
        labels = []
        if last.data_source in PROVISIONAL_SOURCES:
            labels.append("provisional: WFP's first markets this month, replaced when WFP completes it")
        if last.data_source == "Web_search":
            labels.append("web price from a named, dated website, lower priority than partner data")
        if (run_date - last.date).days > STALE_DAYS:
            labels.append(f"no real price in the last {STALE_DAYS} days: today's starting price is an estimate")
        if name in RETAIL_ONLY:
            labels.append("shop (retail) price, not wholesale")
        if labels:
            f["labels"] = labels
    if fc:
        start = fc.get("last_known_price")
        f["forecast_start_price_ngn_per_tonne"] = round(start) if start else None
        f["forecast_start_is_estimate"] = bool(fc.get("start_is_estimate"))
        for key, label in (("weekly", "forecast_1_week"), ("monthly", "forecast_1_month")):
            h = (fc.get("horizons") or {}).get(key) or {}
            vals, dates = (h.get("ensemble") or {}).get("values") or [], h.get("dates") or []
            if vals and start:
                f[label] = {"price_ngn_per_tonne": round(vals[-1]),
                            "for_date": pd.Timestamp(dates[-1]).strftime("%d %b %Y") if dates else None,
                            "change_pct": pct(start, vals[-1])}
        ch = fc.get("champion") or {}
        if ch.get("accuracy_4w") is not None:
            f["forecast_method_accuracy_last_4_weeks_pct"] = ch["accuracy_4w"]
    card = ((drivers or {}).get("commodities") or {}).get(name) or {}
    factors = []
    for k in FACTOR_ORDER:
        c = (card.get("factors") or {}).get(k)
        if c and c.get("status") not in (None, "not measured", "no data"):
            factors.append({"factor": k, **{fk: c[fk] for fk in FACTOR_FIELDS if c.get(fk) not in (None, "")}})
    if factors:
        f["price_factors"] = factors
    if card.get("summary"):
        f["factor_summary"] = card["summary"]
    return f


def move_size(f):
    vals = [abs(f.get("real_change_pct") or 0)]
    if f.get("latest_real_price", {}).get("days_old", 999) > 21:
        vals = [0]                                  # an old change isn't news today
    for k in ("forecast_1_week", "forecast_1_month"):
        if f.get(k, {}).get("change_pct") is not None:
            vals.append(abs(f[k]["change_pct"]) * (1 if k == "forecast_1_week" else 0.5))
    return max(vals)


def national_factors(run_date):
    """Fuel, the naira and national food inflation as 'from X to Y', so a script can tell the story."""
    out = {}
    try:
        pet = pd.read_csv(os.path.join(EXT, "wfp_petrol_monthly.csv"), parse_dates=["date"]).sort_values("date")
        pet = pet[pet["date"] <= run_date]
        cur = pet.iloc[-1]
        before = pet[pet["date"] <= cur["date"] - pd.Timedelta(days=85)].iloc[-1]
        out["fuel"] = {"petrol_ngn_per_litre_now": round(float(cur["petrol_ngn_litre"])),
                       "month_now": cur["date"].strftime("%B %Y"),
                       "petrol_ngn_per_litre_3_months_before": round(float(before["petrol_ngn_litre"])),
                       "month_before": before["date"].strftime("%B %Y"),
                       "change_pct": pct(float(before["petrol_ngn_litre"]), float(cur["petrol_ngn_litre"])),
                       "source": f"WFP market prices ({int(cur['markets'])} North-East markets)",
                       "why_it_matters": "Most food reaches market by road, so the price of fuel feeds into "
                                         "transport costs and then into market prices."}
    except Exception as e:
        logger.warning(f"  Fuel facts not available: {e!r}")
    try:
        fx = pd.read_csv(os.path.join(EXT, "cbn_usd_daily.csv"), parse_dates=["date"]).sort_values("date")
        fx = fx[fx["date"] <= run_date]
        cur = fx.iloc[-1]
        before = fx[fx["date"] <= cur["date"] - pd.Timedelta(days=30)].iloc[-1]
        out["exchange_rate"] = {"naira_per_us_dollar_now": round(float(cur["ngn_per_usd"])),
                                "date_now": cur["date"].strftime("%d %b %Y"),
                                "naira_per_us_dollar_30_days_before": round(float(before["ngn_per_usd"])),
                                "date_before": before["date"].strftime("%d %b %Y"),
                                "change_pct": pct(float(before["ngn_per_usd"]), float(cur["ngn_per_usd"])),
                                "source": "Central Bank of Nigeria (official rate)",
                                "why_it_matters": "A weaker naira (more naira per dollar) makes imported fuel, "
                                                  "fertiliser and food dearer, and pays exporters more in naira."}
    except Exception as e:
        logger.warning(f"  Exchange-rate facts not available: {e!r}")
    try:
        inf = pd.read_csv(os.path.join(EXT, "cbn_inflation_monthly.csv"), parse_dates=["period", "published"])
        inf = inf[inf["published"] <= run_date].sort_values("period")
        cur, prev = inf.iloc[-1], inf.iloc[-2]
        out["national_food_inflation"] = {"food_inflation_now_pct": round(float(cur["food_yoy"]), 2),
                                          "month_now": cur["period"].strftime("%B %Y"),
                                          "food_inflation_month_before_pct": round(float(prev["food_yoy"]), 2),
                                          "month_before": prev["period"].strftime("%B %Y"),
                                          "source": "NBS (via the Central Bank of Nigeria)",
                                          "meaning": "how much more food costs than a year before"}
    except Exception as e:
        logger.warning(f"  National inflation facts not available: {e!r}")
    return out


def state_food_inflation(cpi, state, run_date):
    if cpi is None:
        return None
    rows = cpi[(cpi["state"] == state)
               & (cpi["period"] + pd.Timedelta(days=CPI_PUBLISH_LAG_DAYS) <= run_date)].sort_values("period")
    if rows.empty:
        return None
    cur = rows.iloc[-1]
    out = {"food_inflation_pct": round(float(cur["food_yoy"]), 2),
           "food_prices_change_in_the_month_pct": round(float(cur["food_mom"]), 2),
           "month": cur["period"].strftime("%B %Y"),
           "source": f"NBS state CPI, {cur['period']:%B %Y}",
           "meaning": "food_inflation_pct: how much more food costs in this state than a year before; "
                      "food_prices_change_in_the_month_pct: the change from the month before"}
    if len(rows) > 1:
        prev = rows.iloc[-2]
        out["food_inflation_month_before_pct"] = round(float(prev["food_yoy"]), 2)
        out["month_before"] = prev["period"].strftime("%B %Y")
    return out


def state_weather(weather, state, run_date):
    rep = next((r for r in (weather or {}).get("report", []) if r.get("state") == state), None)
    if not rep:
        return None
    end = run_date + pd.Timedelta(days=6)
    days = [d for d in rep.get("days", []) if run_date <= pd.Timestamp(d["date"]) <= end]
    if not days:
        return None
    conds = pd.Series([d.get("condition") for d in days]).mode()
    return {"market_city": rep.get("city"),
            "rain_mm_next_7_days": round(sum(d.get("rain_mm") or 0 for d in days)),
            "rainy_days_next_7_days": sum(1 for d in days if (d.get("rain_mm") or 0) >= 1),
            "highest_temperature_c": round(max(d.get("high_c") or 0 for d in days)),
            "mostly": conds.iloc[0] if len(conds) else None,
            "source": "MET Norway forecast"}


def state_commodity(sc):
    measured = str(sc.get("factor_source", "")).startswith("measured")
    return {"state_price_now_ngn_per_tonne": round(float(sc["state_price"])),
            "gap_vs_national_price_pct": round((float(sc["price_factor"]) - 1) * 100, 1),
            "gap_basis": "measured from WFP market prices 2019-2023" if measured
                         else "estimate: no measured state price gap yet"}
    # not "main growing state": zones_config's state_primary lists big markets too (Lagos: hibiscus, cocoa),
    # so it only steers which commodities a zone features and is never said as a fact


def pick_for_zone(facts, grown, zone_idx, run_date):
    """Biggest moves among the zone's listed commodities, then the biggest moves overall, then a rotation."""
    ranked = [f["commodity"] for f in sorted(facts, key=move_size, reverse=True) if move_size(f) >= 0.5]
    chosen = []
    for c in [c for c in ranked if c in grown] + [c for c in ranked if c not in grown]:
        if len(chosen) < N_PER_ZONE and c not in chosen:
            chosen.append(c)
    order = [c for c in COMMODITIES if c not in chosen]
    start = (run_date.toordinal() + zone_idx * 3) % len(order)  # quiet day: zones don't all pick the same
    queue = order[start:] + order[:start]
    queue = [c for c in queue if c in grown] + [c for c in queue if c not in grown]
    while len(chosen) < N_PER_ZONE and queue:
        chosen.append(queue.pop(0))
    return chosen


CARD_KEEP = ["factor", "reading", "change", "why_it_matters", "measured", "price_effect", "price_effect_text"]


def zone_facts(zone, zone_idx, facts_by, zonal, weather, cpi, national, run_date):
    states = list(((zonal.get("zones") or {}).get(zone) or {}).get("states") or {})
    zs = zonal["zones"][zone]["states"]
    grown = {c for st in states for c, v in zs[st].items() if isinstance(v, dict) and v.get("is_primary")}
    picks = pick_for_zone(list(facts_by.values()), grown, zone_idx, run_date)
    commodities = []
    for c in picks:
        f = facts_by[c]
        block = {k: f[k] for k in ("commodity", "latest_real_price", "real_change_pct", "forecast_1_week",
                                   "forecast_1_month", "labels") if f.get(k) is not None}
        block["why_featured"] = ("one of this zone's main commodities, and one of today's biggest moves" if c in grown
                                 and move_size(f) >= 0.5 else "one of today's biggest moves" if move_size(f) >= 0.5
                                 else "in today's rotation (prices are quiet)")
        block["price_factors"] = [{k: card[k] for k in CARD_KEEP if card.get(k) not in (None, "")}
                                  for card in f.get("price_factors", [])]
        block["in_each_state"] = {st: state_commodity(zs[st][c]) for st in states if c in zs[st]}
        commodities.append(block)
    return {"date": run_date.strftime("%d %B %Y"), "zone": zone, "states": states,
            "zone_description": zonal["zones"][zone].get("description"),
            "forecast_note": "State forecasts move by the same percentage as the national forecast.",
            "national_factors": national,
            "commodities": commodities,
            "state_background": {st: {k: v for k, v in (("food_inflation", state_food_inflation(cpi, st, run_date)),
                                                         ("weather", state_weather(weather, st, run_date))) if v}
                                 for st in states}}


def load_json(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def build_facts(run_date):
    day = run_date.strftime("%Y-%m-%d")
    forecasts = load_json(os.path.join(FORECAST_DIR, f"forecast_validated_{day}.json"))
    if forecasts is None:
        raise FileNotFoundError(f"no validated forecast for {day}")
    zonal = load_json(os.path.join(ZONAL_DIR, f"zonal_forecast_{day}.json"))
    if zonal is None:
        raise FileNotFoundError(f"no zonal forecast for {day}")
    drivers = load_json(os.path.join(INTEL_DIR, f"drivers_{day}.json"))
    if drivers is None:
        logger.warning(f"  No price-factor file for {day}: scripts will have fewer reasons")
    weather = load_json(os.path.join(INTEL_DIR, f"weather_{day}.json"))
    cpi = None
    if os.path.exists(STATE_CPI_PATH):
        cpi = pd.read_csv(STATE_CPI_PATH, parse_dates=["period"])
    else:
        logger.warning("  No NBS state CPI file: scripts will not have state food inflation")
    master = pd.read_csv(PATHS["master"], usecols=["commodity", "date", "price_ngn_mt", "data_source", "record_type"],
                         low_memory=False)
    master["date"] = pd.to_datetime(master["date"], errors="coerce")
    master["price_ngn_mt"] = pd.to_numeric(master["price_ngn_mt"], errors="coerce")
    master = master.dropna(subset=["date", "price_ngn_mt"])
    facts_by = {c: commodity_facts(c, forecasts.get(c), master, drivers, run_date) for c in COMMODITIES}
    national = national_factors(run_date)
    zones = [z for z in ZONE_ORDER if z in (zonal.get("zones") or {})]
    return [zone_facts(z, i, facts_by, zonal, weather, cpi, national, run_date) for i, z in enumerate(zones)]


# ── 2. Number check ──────────────────────────────────────────────────────────

MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}
NUM_RE = re.compile(r"(?<![\w.])(?:₦|N|\$)?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?"
                    r"(%|percent|per cent|thousand|million|billion|bn|k\b|m\b)?", re.IGNORECASE)


def numbers_in(text):
    """(value, tolerance, is_percent, as_written) for each number in a text."""
    out = []
    for m in NUM_RE.finditer(text):
        whole, dec, unit = m.group(1).replace(",", ""), m.group(2) or "", (m.group(3) or "").lower()
        is_pct = unit in ("%", "percent", "per cent")
        mult = 1 if is_pct else MULT.get(unit, 1)
        value = float(whole + dec) * mult
        step = (10 ** -(len(dec) - 1) if dec else 1) * mult
        out.append((value, step / 2 + 1e-9, is_pct, m.group(0).strip()))
    return out


def fact_numbers(obj, key=""):
    """Every number in the fact sheet; a field named *pct* is a percentage."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from fact_numbers(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from fact_numbers(v, key)
    elif isinstance(obj, bool) or obj is None:
        return
    elif isinstance(obj, (int, float)):
        yield float(obj), "pct" in key
    elif isinstance(obj, str):
        for v, _, p, _ in numbers_in(obj):
            yield v, p


def allowed_numbers(facts):
    vals = set(fact_numbers(facts))
    for v, p in list(vals):
        if not p:
            vals.add((v / 1000, False))            # per kg for any per-tonne price
            vals.add((v * 1000, False))
        vals.add((abs(v), p))
    return vals


def check_numbers(texts, facts):
    allowed = allowed_numbers(facts)
    bad = []
    for text in texts:
        for value, tol, is_pct, written in numbers_in(text):
            if not is_pct and float(value).is_integer() and (value <= 31 or 1990 <= value <= 2100):
                continue                            # dates, counts, years
            tol = max(tol, abs(value) * 0.005)
            if not any(p == is_pct and abs(abs(value) - a) <= tol for a, p in allowed):
                bad.append(written)
    return sorted(set(bad))


# ── 3. Writers ───────────────────────────────────────────────────────────────

SYSTEM = """You write the daily "why prices are moving" video script for one geopolitical zone of Nigeria, for
Agrolinking, a Nigerian agricultural price-intelligence service. The audience is farmers, traders, buyers and
agribusiness staff on Instagram. Agrolinking already posts the forecast numbers; this script explains the REASONS.

You receive a JSON fact sheet for one zone and its 2 states. Write one thing, script: a voiceover of about 60
seconds, around 150 spoken words, that tells the story like you are explaining it to a friend at the market.
- Very simple English. Short sentences. No jargon: say "food now costs 7% more than a year ago", not
  "year-on-year food CPI".
- Open with the zone and the biggest move, e.g. "Beans are forecast to rise 3% next week. So what is going on?"
- For each commodity in "commodities": say the move (from forecast_1_week or forecast_1_month, or the real price
  change with its source and week), then tell the story of the reasons, one after another, e.g.:
  "First, transport. Petrol now sells for N1,452 a litre, up from N1,370 in August. Beans travel a long way by
  road, so that adds to what traders pay." Use national_factors (fuel, exchange rate, national food inflation,
  with their from-to figures), the commodity's price_factors (season, weather and rainy season in its growing
  areas, world price, and why_it_matters for this crop), and state_background.
- Then what is different in each of the zone's 2 states: its food inflation and how it changed
  (state_background.food_inflation), its weather this week (state_background.weather), and how its price
  compares with the national price (in_each_state). Do not say a state grows a crop - the sheet does not say.
- Close with "Follow Agrolinking for tomorrow's prices."
- No headings, no emoji, no stage directions, no hashtags.

Rules, all strict:
- Use only facts and numbers in the fact sheet. Do not mention any factor that is not in it (for example roads,
  electricity, insecurity or strikes) - we have no data on those. Write numbers in digits. Do not compute new
  numbers (no differences, averages or totals); you may round a figure the sheet gives. Keep numbers few.
- Say "forecast" for anything from forecast_1_week / forecast_1_month, and never present it as certain.
- Cause and effect: never write "due to", "because of", "caused by" or "led to" for a factor, unless that factor
  has measured: true and a price_effect. Tell the story with wording such as "adds to transport costs", "is
  pushing costs up", "usually lifts prices", "eases the pressure", "is one to watch".
- If a factor points the other way from the move, say so honestly ("fuel is still pushing costs up, but...").
  Never pretend a factor explains a move it goes against.
- The forecast moves by the same percentage in every state. Never say one state is forecast to rise or fall
  more than another. A state price gap is a price LEVEL difference; if its gap_basis says estimate, say
  "about" and that it is an estimate.
- If a commodity has labels (estimate, provisional, shop price, no recent real price), say so briefly.
- If nothing moved, say prices are steady and what the factors are doing; do not invent drama.
- No investment, buying or selling advice."""

SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["script"], "properties": {"script": {"type": "string"}}}


def write_with_claude(facts):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None, "ANTHROPIC_API_KEY not set"
    try:
        import anthropic
    except ImportError:
        return None, "anthropic package not installed"
    ws = os.environ.get("ANTHROPIC_WORKSPACE_ID")         # same as 10_web_price_search.py
    client = anthropic.Anthropic(default_headers={"anthropic-workspace-id": ws} if ws else None)
    messages = [{"role": "user", "content": "Today's fact sheet:\n" + json.dumps(facts, ensure_ascii=False, indent=1)}]
    for attempt in (1, 2):
        try:
            resp = client.beta.messages.create(
                model=MODEL, max_tokens=16000, system=SYSTEM, messages=messages,
                betas=["server-side-fallback-2026-07-01"],
                extra_body={"fallbacks": "default",
                            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}},
            )
        except anthropic.APIStatusError as e:
            return None, f"API error {e.status_code}: {e.message}"
        except anthropic.APIConnectionError as e:
            return None, f"API connection error: {e}"
        if resp.stop_reason == "refusal":
            return None, "the model declined"
        if resp.stop_reason == "max_tokens":
            return None, "response cut off at max_tokens"
        text = "".join(b.text for b in resp.content if b.type == "text")
        try:
            out = json.loads(text)
        except json.JSONDecodeError:
            return None, "response was not valid JSON"
        bad = check_numbers([out["script"]], facts)
        out["usage"] = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
        if not bad:
            out["attempts"] = attempt
            return out, None
        logger.warning(f"  Draft {attempt} used numbers not in the fact sheet: {bad}")
        messages += [{"role": "assistant", "content": text},
                     {"role": "user", "content": "These numbers are not in the fact sheet: " + ", ".join(bad)
                      + ". Rewrite the script using only numbers from the fact sheet."}]
    return None, f"numbers not in the fact sheet after 2 drafts: {bad}"


def move_sentence(f):
    """The move: the 1-week forecast, else the 1-month one, else a recent real change."""
    for key, when in (("forecast_1_week", "next week"), ("forecast_1_month", "over the next month")):
        ch = (f.get(key) or {}).get("change_pct")
        if ch is not None and abs(ch) >= 0.5:
            return f"{f['commodity']} is forecast to {'rise' if ch > 0 else 'fall'} {abs(ch):.1f}% {when}."
    ch, lr = f.get("real_change_pct"), f.get("latest_real_price") or {}
    if ch is not None and abs(ch) >= 0.5 and lr.get("days_old", 999) <= 21:
        return (f"{f['commodity']} {'rose' if ch > 0 else 'fell'} {abs(ch):.1f}% "
                f"({lr.get('source', 'source not recorded')}, week of {lr.get('week_of')}).")
    return f"{f['commodity']} prices are steady."


def card(f, factor):
    return next((c for c in f.get("price_factors", []) if c.get("factor") == factor), {})


def move_dir(f):
    """+1 rising, -1 falling, 0 steady - the same move move_sentence() describes."""
    for key in ("forecast_1_week", "forecast_1_month"):
        ch = (f.get(key) or {}).get("change_pct")
        if ch is not None and abs(ch) >= 0.5:
            return 1 if ch > 0 else -1
    ch = f.get("real_change_pct")
    if ch is not None and abs(ch) >= 0.5 and (f.get("latest_real_price") or {}).get("days_old", 999) <= 21:
        return 1 if ch > 0 else -1
    return 0


def fuel_story(nat, f):
    fu = nat.get("fuel")
    if not fu or fu.get("change_pct") is None:
        return []
    up = fu["change_pct"] > 0
    s = [f"First, transport. Petrol now sells for N{fu['petrol_ngn_per_litre_now']:,} a litre, "
         f"{'up' if up else 'down'} from N{fu['petrol_ngn_per_litre_3_months_before']:,} in "
         f"{fu['month_before'].split()[0]}."]
    effect = "adds to transport costs" if up else "eases transport costs"
    if move_dir(f) and (move_dir(f) > 0) != up:
        s.append(f"That still {effect}, so it is not what moved the price this time.")
    else:
        s.append(f"Most food reaches market by road, so that {effect}.")
    return s


def naira_story(nat, f):
    fx = nat.get("exchange_rate")
    if not fx or abs(fx.get("change_pct") or 0) < 0.5:
        return []
    weaker = fx["change_pct"] > 0
    s = [f"Next, the naira. A dollar now costs N{fx['naira_per_us_dollar_now']:,}, against "
         f"N{fx['naira_per_us_dollar_30_days_before']:,} a month ago, so the naira is "
         f"{'weaker' if weaker else 'stronger'}."]
    why = card(f, "exchange_rate").get("why_it_matters")
    if why:
        s.append(why.rstrip(".") + ".")
    return s


def season_story(f):
    c = card(f, "season")
    if c.get("measured") and c.get("price_effect_text"):
        return [c["price_effect_text"].rstrip(".") + "."]
    w = card(f, "weather")
    return [f"In its growing areas: {w['reading'][0].lower() + w['reading'][1:]}."] if w.get("reading") else []


def state_story(st, bg, comm):
    """Short on purpose (the template has to fit ~60 s): food prices, one price-level line, rain if any."""
    out = []
    fi = bg.get("food_inflation")
    if fi:
        mom = fi["food_prices_change_in_the_month_pct"]
        out.append(f"In {st}, food prices {'rose' if mom > 0 else 'fell'} {abs(mom):.1f}% in "
                   f"{fi['month'].split()[0]}, NBS says.")
    sc = (comm[0].get("in_each_state", {}).get(st) if comm else None)
    if sc and abs(sc["gap_vs_national_price_pct"]) >= 0.5:
        gap = sc["gap_vs_national_price_pct"]
        out.append(f"{comm[0]['commodity']} there usually sells about {abs(gap):.0f}% "
                   f"{'above' if gap > 0 else 'below'} the national price"
                   f"{', an estimate' if sc['gap_basis'].startswith('estimate') else ''}.")
    w = bg.get("weather")
    if w and w.get("rain_mm_next_7_days", 0) >= 5:
        out.append(f"Expect about {w['rain_mm_next_7_days']} mm of rain in {w['market_city']} this week.")
    return out


def write_with_template(facts):
    nat, comm = facts.get("national_factors", {}), facts.get("commodities", [])
    script = [f"What is moving food prices in the {facts['zone']} today, {facts['date']}."]
    for i, f in enumerate(comm):
        script.append(move_sentence(f))
        script.append("So what is behind it?")
        script += fuel_story(nat, f) if i == 0 else (naira_story(nat, f) or season_story(f))
        if f.get("labels"):
            script.append(f"Note: {f['labels'][0]}.")
    for st in facts.get("states", []):
        script += state_story(st, facts.get("state_background", {}).get(st, {}), comm)
    script.append("Follow Agrolinking for tomorrow's prices.")
    return {"script": " ".join(script)}


# ── 4. Run ───────────────────────────────────────────────────────────────────

def run(run_date, template_only=False):
    day = run_date.strftime("%Y-%m-%d")
    zones = build_facts(run_date)
    results, md = [], [f"# Why prices are moving: video scripts by zone, {run_date:%d %B %Y}", ""]
    for facts in zones:
        picks = [c["commodity"] for c in facts["commodities"]]
        logger.info(f"  {facts['zone']} ({', '.join(facts['states'])}): {', '.join(picks)}")
        out, why = (None, "--template") if template_only else write_with_claude(facts)
        writer = f"Claude ({MODEL})" if out else "template"
        if not out:
            if not template_only:
                logger.warning(f"  {facts['zone']}: Claude draft not used ({why}): using the template")
            out = write_with_template(facts)
        remaining = check_numbers([out["script"]], facts)
        words = len(out["script"].split())
        md += [f"## {facts['zone']} ({' and '.join(facts['states'])})", "",
               f"*About {round(words / 2.5)} seconds ({words} words). Commodities: {', '.join(picks)}. "
               f"Written by: {writer}.*", "", out["script"], ""]
        results.append({"zone": facts["zone"], "states": facts["states"], "commodities": picks, "writer": writer,
                        "claude_not_used_because": None if writer != "template" else why,
                        "words": words, "numbers_not_in_fact_sheet": remaining, "usage": out.get("usage"),
                        "attempts": out.get("attempts"), "script": out["script"], "facts": facts})
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, f"script_{day}.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md))
    with open(os.path.join(OUT_DIR, f"content_{day}.json"), "w", encoding="utf-8") as fh:
        json.dump({"date": day, "zones": results}, fh, ensure_ascii=False, indent=1)
    writers = sorted({r["writer"] for r in results})
    logger.success(f"Daily content written: {len(results)} zone scripts ({', '.join(writers)}) "
                   f"-> outputs/content/script_{day}.md")
    return results


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--template", action="store_true", help="skip Claude and use the fixed template")
    a = ap.parse_args()
    try:
        run(pd.Timestamp(a.date), a.template)
    except Exception as e:                  # content must never stop the daily run
        logger.error(f"Daily content not written: {e!r}")
