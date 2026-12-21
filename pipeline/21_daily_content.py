"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Daily content: one ~60-second video script a day on ONE commodity, picked at
random, telling in simple English why its price is rising or falling - the
story of the factors behind the move, for Nigeria as a whole.

Asked for by management (1 Dec 2026): the daily Instagram forecast video
only gives numbers; this script gives the reasons. John (3 Dec 2026): script
only (the content team writes articles), one random commodity a day, national
not per zone, one API call a day to keep the cost down, story wording
without "due to".

How it works:
  1. The commodity of the day: the 18 commodities are shuffled at random,
     a new shuffle every 18 days, so the pick looks random but each one comes
     up once before any repeats (and a re-run on the same day picks the same).
  2. Its fact sheet, from today's run only:
     - the move: latest real price and the ones before (source, week, weeks in
       a row up or down), the 1-week and 1-month forecast;
     - why OUR forecast moves: the forecast rule this commodity uses, in plain
       words with its numbers (hold the last real price / creep up with food
       inflation / follow the last 6 months' trend / follow the seasonal
       pattern measured on real prices). This is what makes the daily ~1%
       moves, so it is the most honest daily reason;
     - the market factors: fuel, the naira and food inflation as "from X to
       Y"; NBS price groups (farm produce, imported food, energy, transport -
       month and year change); the crop calendar (harvest now, lean season,
       festive season); export prices (Eurostat EU import value, FAO West
       African markets); AFEX exchange prices over 4 weeks; and the cards
       from price_drivers.py (season, weather, rainy season, world price).
  3. Claude writes the script from it (one call). Every number must be in the
     fact sheet (within rounding) or the draft is rejected; one retry names
     the bad numbers, then the fixed template is used instead.
     Without ANTHROPIC_API_KEY (or if the API fails) the template is used.

Honesty rules (as price_drivers.py, agreed with John 16 Oct 2026, kept 3 Dec):
  - A factor "adds to costs" / "usually lifts prices" is general knowledge;
    "because of" / "due to" is only said where the effect is MEASURED on our
    real prices (today: the seasonal pattern, price_effect on the card).
  - A factor that points the other way from the move is said honestly.
  - Estimates and provisional prices are named as such.

Writes outputs/content/script_<date>.md and content_<date>.json (fact sheet,
writer, number check, tokens). Never fails the run.
Run: python pipeline/21_daily_content.py [--date YYYY-MM-DD] [--commodity NAME] [--template]
Needs: data/external/nbs_cpi_groups.csv (fetch_nbs_cpi_groups.py, step 00l); works without it.
"""

import argparse
import json
import os
import random
import re
import sys
from datetime import datetime

import pandas as pd
from loguru import logger

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import (PATHS, COMMODITIES, REAL_SOURCES, PROVISIONAL_SOURCES,
                             HARVEST_MONTHS, LEAN_MONTHS, RETAIL_ONLY)
from pipeline.afex_median import AFEX_DIFFERENT_GRADE, AFEX_SUSPECT, FROZEN_DAYS, unchanged_run

logger.remove()
logger.add(sys.stdout, format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}", level="INFO")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORECAST_DIR = os.path.join(BASE, "outputs", "forecasts", "validated")
INTEL_DIR = os.path.join(BASE, "outputs", "intelligence")
OUT_DIR = os.path.join(BASE, "outputs", "content")
EXT = os.path.join(BASE, "data", "external")
RAW = os.path.join(BASE, "data", "raw")
NBS_PUBLISH_LAG_DAYS = 45      # NBS publishes a month's CPI about the 15th of the next month
MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December"]
COCOA_MID_CROP = [5, 6, 7, 8]
FESTIVE_MONTHS = [12, 1]           # Christmas and New Year
# AFEX products quoted in the script. No yellow maize: AFEX's maize is white
# maize (Mansa Markets, 3 Nov 2026) - the 12 Dec script quoted it as "maize ...
# up 32%" for yellow maize (audit D3). Different-grade, suspect and frozen AFEX
# prices are left out as the cross-check leaves them out (afex_median.py).
AFEX_NAMES = {"Cashew Nuts": "cashew", "Cocoa": "cocoa", "Ginger": "ginger", "Sesame": "sesame",
              "Sorghum": "sorghum", "Soybeans": "soybean", "Maize (white)": "maize"}

MODEL = "claude-opus-5-5"
STALE_DAYS = 45                # as data_status: older than this is not a recent real price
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
    eggs = name == "Eggs"   # priced per crate of 30, not per tonne (review 21 Dec 2026)
    f = {"commodity": name, "unit": ("naira per crate of 30 eggs (shop price)" if eggs
                                     else "naira per tonne (wholesale unless noted)")}
    hist = real_history(master, name, run_date)
    if len(hist):
        last = hist.iloc[-1]
        f["latest_real_price"] = {"price_ngn_per_tonne": round(float(last.price_ngn_mt)),
                                  "price_ngn_per_kg": None if eggs else round(float(last.price_ngn_mt) / 1000),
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
        for key, label in (("weekly", "forecast_1_week"), ("monthly", "forecast_1_month"),
                           ("3_months", "forecast_3_months")):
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


def commodity_of_the_day(run_date):
    """Random, but fair: a fresh shuffle of all commodities every len(COMMODITIES) days."""
    n = len(COMMODITIES)
    day = run_date.toordinal()
    order = list(COMMODITIES)
    random.Random(day // n).shuffle(order)
    return order[day % n]


def national_factors(run_date):
    """Fuel, the naira and food inflation as 'from X to Y', so the script can tell the story."""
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
                       "source": f"WFP market prices ({int(cur['markets'])} North-East markets)"}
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
                                "source": "Central Bank of Nigeria (official rate)"}
    except Exception as e:
        logger.warning(f"  Exchange-rate facts not available: {e!r}")
    try:
        inf = pd.read_csv(os.path.join(EXT, "cbn_inflation_monthly.csv"), parse_dates=["period", "published"])
        inf = inf[inf["published"] <= run_date].sort_values("period")
        cur, prev = inf.iloc[-1], inf.iloc[-2]
        out["food_inflation"] = {"food_inflation_now_pct": round(float(cur["food_yoy"]), 2),
                                 "month_now": cur["period"].strftime("%B %Y"),
                                 "food_inflation_month_before_pct": round(float(prev["food_yoy"]), 2),
                                 "month_before": prev["period"].strftime("%B %Y"),
                                 "source": "NBS (via the Central Bank of Nigeria)",
                                 "meaning": "how much more food costs than a year before"}
    except Exception as e:
        logger.warning(f"  Food inflation facts not available: {e!r}")
    return out


def span(months):
    return f"{MONTH_NAMES[months[0]]} to {MONTH_NAMES[months[-1]]}"


def recent_real_prices(name, master, run_date, n=6):
    """The last few real prices, and how many in a row have moved the same way (weekly or monthly
    prices: WFP's are monthly, so "3 in a row" is three months, not three weeks)."""
    h = real_history(master, name, run_date).tail(n)
    if h.empty:
        return None
    rows = [{"week_of": r.date.strftime("%d %b %Y"), "price_ngn_per_tonne": round(float(r.price_ngn_mt)),
             "source": SOURCE_NAMES.get(r.data_source, r.data_source)} for r in h.itertuples()]
    steps = [b - a for a, b in zip(h["price_ngn_mt"].tolist(), h["price_ngn_mt"].tolist()[1:])]
    run, way = 0, 0
    for d in reversed(steps):
        sign = (d > 0) - (d < 0)
        if sign == 0 or (way and sign != way):
            break
        way, run = sign, run + 1
    out = {"prices": rows}
    if run >= 2:
        gap_days = float(h["date"].diff().dt.days.tail(run).median())
        period = "months" if gap_days >= 25 else "weeks"
        out["weeks_in_a_row"] = {"count": run, "direction": "rising" if way > 0 else "falling",
                                 "period": period}
    return out


METHOD_WORDS = {
    "naive": "holds the price at the latest real price - in testing, nothing beat that for this commodity",
    "infl": "lets the price creep up slowly with food inflation",
    "trend": "follows part of the real price trend of the last 6 months",
    "season": "follows the seasonal pattern measured on this commodity's own real prices over past years",
    "mix": "half follows food inflation, half follows the real price trend of the last 6 months",
    "season+infl": "follows half the seasonal pattern plus a slow creep with food inflation",
}


def method_words(m):
    kind = m if m in METHOD_WORDS else m.split("@")[0]
    return METHOD_WORDS.get(kind)


def forecast_basis(name, fc, f, master, run_date, nat):
    """Why OUR forecast moves - the rule this commodity's forecast follows, with its own numbers."""
    ch = (fc or {}).get("champion") or {}
    method = ch.get("method")
    if not method:
        return None
    near, _, longer = method.partition(">")
    out = {"rule": method_words(near) or "a statistical rule"}
    if longer and method_words(longer):
        out["longer_term_rule"] = method_words(longer)
    used = {near.split("@")[0], longer.split("@")[0]} | ({"infl", "season"} if "season+infl" in method else set())
    fi = (nat.get("food_inflation") or {}).get("food_inflation_now_pct")
    if ({"infl", "mix", "season+infl"} & used) and fi is not None:
        out["food_inflation_used_pct"] = fi
    if {"trend", "mix"} & used:
        h = real_history(master, name, run_date)
        if len(h):
            last = h.iloc[-1]
            back = h[h["date"] <= last.date - pd.Timedelta(weeks=26)]
            if len(back):
                out["real_price_change_last_6_months_pct"] = pct(float(back.iloc[-1].price_ngn_mt),
                                                                  float(last.price_ngn_mt))
    if "season" in near or "season" in longer:
        card_ = next((c for c in f.get("price_factors", []) if c.get("factor") == "season"), {})
        if card_.get("price_effect_text"):
            out["seasonal_pattern"] = card_["price_effect_text"]
    out["note"] = ("The forecast starts from the latest real price and moves a little each day along this rule; "
                   "when a new real price arrives, it starts again from that price.")
    if ch.get("accuracy_4w") is not None:
        out["accuracy_last_4_weeks_pct"] = ch["accuracy_4w"]
    return out


def crop_calendar(name, run_date):
    m = run_date.month
    out = {"this_month": MONTH_NAMES[m], "source": "Agrolinking crop calendar (main harvest months)"}
    if name in HARVEST_MONTHS:
        months = HARVEST_MONTHS[name]
        out["main_harvest"] = span(months)
        out["harvest_now"] = m in months
        if out["harvest_now"]:
            out["meaning"] = "harvest time: more of the crop usually reaches markets"
    if name == "Cocoa":
        out["mid_crop"] = span(COCOA_MID_CROP)
    if name in HARVEST_MONTHS and m in LEAN_MONTHS:
        out["lean_season"] = "June to August, before the main harvest: last year's stocks run low"
    if m in FESTIVE_MONTHS:
        out["festive_season"] = "Christmas and New Year: households and traders usually buy more food"
    return out


def nbs_price_groups(run_date):
    """NBS CPI groups for the latest published month: change on the month and on the year."""
    path = os.path.join(EXT, "nbs_cpi_groups.csv")
    if not os.path.exists(path):
        return None
    d = pd.read_csv(path, parse_dates=["period"])
    d = d[d["period"] + pd.Timedelta(days=NBS_PUBLISH_LAG_DAYS) <= run_date]
    if d.empty:
        return None
    p = d.pivot(index="period", columns="group", values="index").sort_index()
    last = p.index[-1]
    out = {"month": last.strftime("%B %Y"), "source": "NBS CPI and Inflation Report (Table 2)",
           "meaning": "how much prices in each group changed in the month, and against a year before"}
    keys = {"Farm produce": "farm_produce", "Imported food": "imported_food", "Energy": "energy",
            "Transport": "transport", "Food": "all_food"}
    for g, k in keys.items():
        if g not in p:
            continue
        s = p[g]
        row = {"change_in_the_month_pct": pct(float(s.iloc[-2]), float(s.iloc[-1])) if len(s) > 1 else None}
        year_ago = last - pd.DateOffset(years=1)
        if year_ago in s.index:
            row["change_on_a_year_before_pct"] = pct(float(s.loc[year_ago]), float(s.iloc[-1]))
        out[k] = row
    out["energy_covers"] = "fuel for cooking, lighting and generators, such as diesel, kerosene, gas and electricity"
    return out


def export_prices(name, run_date):
    path = os.path.join(RAW, "export_prices.csv")
    if not os.path.exists(path):
        return None
    e = pd.read_csv(path, parse_dates=["period"])
    e = e[(e["commodity"] == name) & (e["period"] <= run_date)]
    out = []
    for (region, market), g in e.groupby(["region", "market"]):
        g = g.sort_values("period")
        last = g.iloc[-1]
        if (run_date - last.period).days > 120:
            continue
        row = {"region": region, "market": market, "product": last["product"], "month": last.period.strftime("%B %Y"),
               "price": f"{last.price_local_t:,.0f} {last.currency} per tonne",
               "price_ngn_per_tonne": round(float(last.price_ngn_t)), "price_type": last.price_type,
               "source": last.source_name}
        ago = g[g["period"] == last.period - pd.DateOffset(years=1)]
        if len(ago):
            row["change_on_a_year_before_pct"] = pct(float(ago.iloc[-1].price_local_t), float(last.price_local_t))
        out.append(row)
    return out or None


def afex_prices(name, run_date):
    """AFEX exchange price: average of the last 7 days against the same 7 days 4 weeks earlier
    (single trading days swing a lot - maize moved between N257,000 and N521,000 a tonne in Oct-Nov 2026)."""
    key = AFEX_NAMES.get(name)
    path = os.path.join(RAW, "afex_prices.csv")
    if not key or not os.path.exists(path):
        return None
    a = pd.read_csv(path, parse_dates=["as_of_date"])
    a = a[(a["mansa_commodity"] == key) & (a["price_type"] == "exchange") & (a["as_of_date"] <= run_date)]
    if a.empty or key in AFEX_DIFFERENT_GRADE or key in AFEX_SUSPECT:
        return None
    if unchanged_run(a)[0] >= FROZEN_DAYS:
        return None     # a standing listing, not a traded price
    end = a["as_of_date"].max()
    if (run_date - end).days > 21:
        return None
    now = a[a["as_of_date"] > end - pd.Timedelta(days=7)]["price_ngn_mt"]
    then = a[(a["as_of_date"] > end - pd.Timedelta(days=35)) & (a["as_of_date"] <= end - pd.Timedelta(days=28))]["price_ngn_mt"]
    out = {"product": "white maize" if key == "maize" else key,
           "week_to": end.strftime("%d %b %Y"), "average_last_week_ngn_per_tonne": round(float(now.mean())),
           "source": "AFEX commodity exchange (via Mansa Markets)",
           "note": "exchange prices swing from day to day, so these are 7-day averages"}
    if len(then):
        out["average_4_weeks_before_ngn_per_tonne"] = round(float(then.mean()))
        out["change_pct"] = pct(float(then.mean()), float(now.mean()))
    return out


def build_facts(run_date, commodity=None):
    day = run_date.strftime("%Y-%m-%d")
    with open(os.path.join(FORECAST_DIR, f"forecast_validated_{day}.json"), encoding="utf-8") as fh:
        forecasts = json.load(fh)
    dr_path = os.path.join(INTEL_DIR, f"drivers_{day}.json")
    drivers = None
    if os.path.exists(dr_path):
        with open(dr_path, encoding="utf-8") as fh:
            drivers = json.load(fh)
    else:
        logger.warning(f"  No price-factor file for {day}: the script will have fewer reasons")
    master = pd.read_csv(PATHS["master"], usecols=["commodity", "date", "price_ngn_mt", "data_source", "record_type"],
                         low_memory=False)
    master["date"] = pd.to_datetime(master["date"], errors="coerce")
    master["price_ngn_mt"] = pd.to_numeric(master["price_ngn_mt"], errors="coerce")
    master = master.dropna(subset=["date", "price_ngn_mt"])
    name = commodity or commodity_of_the_day(run_date)
    f = commodity_facts(name, forecasts.get(name), master, drivers, run_date)
    nat = national_factors(run_date)
    for key, value in (("recent_real_prices", recent_real_prices(name, master, run_date)),
                       ("why_our_forecast_moves", forecast_basis(name, forecasts.get(name), f, master, run_date, nat)),
                       ("crop_calendar", crop_calendar(name, run_date)),
                       ("export_prices", export_prices(name, run_date)),
                       ("afex_exchange_price", afex_prices(name, run_date))):
        if value:
            f[key] = value
    groups = nbs_price_groups(run_date)
    if groups:
        nat["nbs_price_groups"] = groups
    return {"date": run_date.strftime("%d %B %Y"), "commodity": f, "national_factors": nat}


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

SYSTEM = """You write the daily "why the price is moving" video script for Agrolinking, a Nigerian agricultural
price-intelligence service. The audience is farmers, traders, buyers and agribusiness staff on Instagram.
Agrolinking already posts the forecast numbers; this script explains the REASONS behind one commodity's move.

You receive a JSON fact sheet for today's commodity, for Nigeria as a whole. Write one thing, script: a voiceover
of about 60 to 75 seconds, 150 to 190 spoken words, that tells the story like you are explaining it to a friend at the
market.
- Very simple English. Short sentences. No jargon: say "food now costs 19% more than a year ago", not
  "year-on-year food CPI".
- Open with the move: the forecast change (forecast_1_week, else forecast_1_month) or the real price change with
  its source and week. Then ask the question, e.g. "So why is this happening?"
- Then give the reasons one after another, e.g. "First, transport. Petrol now sells for N1,452 a litre, up from
  N1,370 in August. Beans travel a long way by road, so that adds to what traders pay." Pick the 3 to 5 that
  matter most for this commodity today, from:
  * why_our_forecast_moves: the rule our forecast follows (in plain words, with its numbers). When the move is a
    forecast, include it: it is the real reason the forecast moves day to day. If the 1-week move and
    forecast_3_months go opposite ways, explain it (e.g. "a short dip before the usual climb to March"). You may say "our forecast follows
    the seasonal pattern" or "our forecast creeps up with food inflation" plainly - that is how it is built.
  * recent_real_prices: what real prices have done recently (e.g. "falling 3 weeks in a row"; use the
    "period" given - WFP prices are monthly, so say "months" when it says months).
  * crop_calendar: harvest time (more supply), lean season, Christmas and New Year demand.
  * national_factors: fuel, the naira and food inflation (with their from-to figures), and nbs_price_groups
    (farm produce, imported food, energy - diesel, kerosene, gas, electricity - and transport, from NBS).
  * export_prices (what buyers abroad or in neighbouring countries pay) and afex_exchange_price (the exchange
    price 4 weeks ago and now).
  * price_factors: season, weather and rainy season in its growing areas, world price, and why_it_matters for
    this crop.
- End with one line that sums it up, then "Follow Agrolinking for tomorrow's prices."
- No headings, no emoji, no stage directions, no hashtags.

Rules, all strict:
- Use only facts and numbers in the fact sheet. Do not mention any factor that is not in it (for example roads,
  electricity, insecurity or strikes) - we have no data on those. Write numbers in digits. Do not compute new
  numbers (no differences, averages or totals); you may round a figure the sheet gives. Keep numbers few.
- Say "forecast" for anything from forecast_1_week / forecast_1_month, and never present it as certain.
- Cause and effect: never write "due to", "because of", "caused by" or "led to" for a market factor, unless that
  factor has measured: true and a price_effect. (Saying what rule our own forecast follows is fine.) Tell the story with wording such as "adds to transport costs", "is
  pushing costs up", "usually lifts prices", "eases the pressure", "is one to watch".
- If a factor points the other way from the move, say so honestly ("fuel is still pushing costs up, but...").
  Never pretend a factor explains a move it goes against.
- If the commodity has labels (estimate, provisional, shop price, no recent real price), say so briefly.
- If nothing moved, say the price is steady and what the factors are doing; do not invent drama.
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


def card(f, factor):
    return next((c for c in f.get("price_factors", []) if c.get("factor") == factor), {})


def against(f, pushes_up):
    """True when a factor pushes the other way from the move."""
    return move_dir(f) != 0 and (move_dir(f) > 0) != pushes_up


def write_with_template(facts):
    f, nat = facts["commodity"], facts.get("national_factors", {})
    s = [f"{move_sentence(f)} So why is this happening?"]
    basis = f.get("why_our_forecast_moves")
    if basis and move_sentence(f).split(" is forecast", 1)[0] != move_sentence(f):
        s.append(f"Our forecast {basis['rule'].split(' - ')[0]}.")
        m3 = (f.get("forecast_3_months") or {}).get("change_pct")
        if basis.get("seasonal_pattern") and m3 is not None and move_dir(f) and (m3 > 0) != (move_dir(f) > 0):
            s.append(f"In past years this has usually been a {'dip' if move_dir(f) < 0 else 'peak'} before the "
                     f"price turns, so the forecast is {'up' if m3 > 0 else 'down'} {abs(m3):.1f}% over 3 months.")
        elif basis.get("seasonal_pattern"):
            s.append(basis["seasonal_pattern"].rstrip(".") + ".")
        elif basis.get("food_inflation_used_pct") is not None:
            s.append(f"Food inflation is {basis['food_inflation_used_pct']:.1f}%, so naira prices drift up slowly.")
    run = (f.get("recent_real_prices") or {}).get("weeks_in_a_row")
    if run:
        s.append(f"Real prices have been {run['direction']} {run['count']} "
                 f"{run.get('period', 'weeks')} in a row.")
    cal = f.get("crop_calendar") or {}
    if cal.get("harvest_now"):
        s.append(f"It is harvest time ({cal['main_harvest']}), so more of it usually reaches markets.")
    if cal.get("festive_season"):
        s.append("Christmas and New Year usually bring more buying.")
    fu = nat.get("fuel")
    if fu and fu.get("change_pct") is not None:
        up = fu["change_pct"] > 0
        s.append(f"First, transport. Petrol now sells for N{fu['petrol_ngn_per_litre_now']:,} a litre, "
                 f"{'up' if up else 'down'} from N{fu['petrol_ngn_per_litre_3_months_before']:,} in "
                 f"{fu['month_before'].split()[0]}.")
        why = card(f, "fuel").get("why_it_matters")
        effect = "adds to transport costs" if up else "eases transport costs"
        s.append(f"That still {effect}, but it is not what moved the price this time." if against(f, up)
                 else (why.rstrip(".") + f". That {effect}." if why
                       else f"Most food goes to market by road, so that {effect}."))
    fx = nat.get("exchange_rate")
    if fx and abs(fx.get("change_pct") or 0) >= 0.5:
        weaker = fx["change_pct"] > 0
        s.append(f"Next, the naira. A dollar now costs N{fx['naira_per_us_dollar_now']:,}, against "
                 f"N{fx['naira_per_us_dollar_30_days_before']:,} a month ago, so the naira is "
                 f"{'weaker' if weaker else 'stronger'}.")
        why = card(f, "exchange_rate").get("why_it_matters")
        if why:
            s.append(why.rstrip(".") + ".")
    fi = nat.get("food_inflation")
    if fi:
        up = fi["food_inflation_now_pct"] > fi["food_inflation_month_before_pct"]
        s.append(f"Then food inflation. Food costs {fi['food_inflation_now_pct']:.1f}% more than a year ago, "
                 f"{'up' if up else 'down'} from {fi['food_inflation_month_before_pct']:.1f}% the month before, "
                 f"so the pressure on prices is {'growing' if up else 'easing'}.")
    g = nat.get("nbs_price_groups") or {}
    if g.get("energy") and g.get("farm_produce"):
        e, fp = g["energy"]["change_in_the_month_pct"], g["farm_produce"]["change_in_the_month_pct"]
        s.append(f"NBS says energy costs, such as diesel and gas, {'rose' if e > 0 else 'fell'} {abs(e):.1f}% in "
                 f"{g['month'].split()[0]}, while farm produce prices {'rose' if fp > 0 else 'fell'} {abs(fp):.1f}%.")
    ax = f.get("afex_exchange_price")
    if ax and ax.get("change_pct") is not None and abs(ax["change_pct"]) >= 1:
        s.append(f"On the AFEX exchange, the average price went from N{ax['average_4_weeks_before_ngn_per_tonne']:,} "
                 f"to N{ax['average_last_week_ngn_per_tonne']:,} a tonne over 4 weeks.")
    season = card(f, "season")
    if basis and basis.get("seasonal_pattern"):
        season = {}                                                     # already said above
    if season.get("measured") and season.get("price_effect_text"):
        s.append(season["price_effect_text"].rstrip(".") + ".")
    else:
        w = card(f, "weather")
        if w.get("reading"):
            s.append(f"In the growing areas: {w['reading'][0].lower() + w['reading'][1:]}.")
    if f.get("labels"):
        s.append(f"Note: {f['labels'][0]}.")
    s.append("Follow Agrolinking for tomorrow's prices.")
    return {"script": " ".join(s)}


# ── 4. Run ───────────────────────────────────────────────────────────────────

def run(run_date, template_only=False, commodity=None):
    day = run_date.strftime("%Y-%m-%d")
    facts = build_facts(run_date, commodity)
    name = facts["commodity"]["commodity"]
    logger.info(f"  Commodity of the day: {name}")
    out, why = (None, "--template") if template_only else write_with_claude(facts)
    writer = f"Claude ({MODEL})" if out else "template"
    if not out:
        if not template_only:
            logger.warning(f"  Claude draft not used ({why}): using the template")
        out = write_with_template(facts)
    remaining = check_numbers([out["script"]], facts)
    os.makedirs(OUT_DIR, exist_ok=True)
    words = len(out["script"].split())
    with open(os.path.join(OUT_DIR, f"script_{day}.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# Why {name} prices are moving: video script, {facts['date']}\n\n*About {round(words / 2.5)} "
                 f"seconds ({words} words). Written by: {writer}.*\n\n{out['script']}\n")
    with open(os.path.join(OUT_DIR, f"content_{day}.json"), "w", encoding="utf-8") as fh:
        json.dump({"date": day, "commodity": name, "writer": writer,
                   "claude_not_used_because": None if writer != "template" else why,
                   "numbers_not_in_fact_sheet": remaining, "usage": out.get("usage"),
                   "attempts": out.get("attempts"), "script": out["script"], "facts": facts},
                  fh, ensure_ascii=False, indent=1)
    logger.success(f"Daily content written ({name}, {writer}, {words} words) -> outputs/content/script_{day}.md")
    return writer, remaining


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--commodity", help="write about this commodity instead of the commodity of the day")
    ap.add_argument("--template", action="store_true", help="skip Claude and use the fixed template")
    a = ap.parse_args()
    try:
        run(pd.Timestamp(a.date), a.template, a.commodity)
    except Exception as e:                  # content must never stop the daily run
        logger.error(f"Daily content not written: {e!r}")
