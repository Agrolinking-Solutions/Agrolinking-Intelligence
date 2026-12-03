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
  2. Its fact sheet, from today's run only: the latest real price and the
     one before (source, week), the 1-week and 1-month forecast, its
     price-factor cards from price_drivers.py (season, weather, rainy season,
     world price, fuel, exchange rate, inflation - why each matters for this
     crop), and fuel, the naira and food inflation as "from X to Y".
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
from config.settings import PATHS, COMMODITIES, REAL_SOURCES, PROVISIONAL_SOURCES

logger.remove()
logger.add(sys.stdout, format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}", level="INFO")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORECAST_DIR = os.path.join(BASE, "outputs", "forecasts", "validated")
INTEL_DIR = os.path.join(BASE, "outputs", "intelligence")
OUT_DIR = os.path.join(BASE, "outputs", "content")
EXT = os.path.join(BASE, "data", "external")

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
    return {"date": run_date.strftime("%d %B %Y"),
            "commodity": commodity_facts(name, forecasts.get(name), master, drivers, run_date),
            "national_factors": national_factors(run_date)}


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
of about 60 seconds, around 150 spoken words, that tells the story like you are explaining it to a friend at the
market.
- Very simple English. Short sentences. No jargon: say "food now costs 19% more than a year ago", not
  "year-on-year food CPI".
- Open with the move: the forecast change (forecast_1_week, else forecast_1_month) or the real price change with
  its source and week. Then ask the question, e.g. "So why is this happening?"
- Then give the reasons one after another, e.g. "First, transport. Petrol now sells for N1,452 a litre, up from
  N1,370 in August. Beans travel a long way by road, so that adds to what traders pay." Use national_factors
  (fuel, the naira, food inflation, with their from-to figures) and the commodity's price_factors (season,
  weather and rainy season in its growing areas, world price, and why_it_matters for this crop). Pick the 3 or 4
  that matter most for this commodity.
- End with one line that sums it up, then "Follow Agrolinking for tomorrow's prices."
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
    fu = nat.get("fuel")
    if fu and fu.get("change_pct") is not None:
        up = fu["change_pct"] > 0
        s.append(f"First, transport. Petrol now sells for N{fu['petrol_ngn_per_litre_now']:,} a litre, "
                 f"{'up' if up else 'down'} from N{fu['petrol_ngn_per_litre_3_months_before']:,} in "
                 f"{fu['month_before'].split()[0]}.")
        why = card(f, "fuel").get("why_it_matters")
        effect = "adds to transport costs" if up else "eases transport costs"
        s.append(f"That still {effect}, but it is not what moved the price this time." if against(f, up)
                 else (why.rstrip(".") + f", so that {effect}." if why else f"Most food goes to market by road, so that {effect}."))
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
    season = card(f, "season")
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
