"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Daily content: a ~60-second video script on WHY prices and forecasts are
moving - the factors behind each move (fuel and transport, inflation, the
exchange rate, season, weather, the rainy season, world prices).

Asked for by management (1 Dec 2026): the daily Instagram forecast video
only gives numbers; this script gives the reasons. Script only (John, 3 Dec
2026): the content team writes articles themselves from it.

How it works:
  1. A fact sheet is built from today's run only: each commodity's latest
     real price and the one before it (source and date), the published
     1-week and 1-month forecast, and the price-factor cards from
     price_drivers.py (weather, season, climate, fuel, exchange rate,
     inflation, world price - each with its own source and date).
  2. Four commodities are picked: the 3 biggest moves (real price change, or
     the forecast's 1-week / 1-month change) plus one in rotation, so every
     commodity gets airtime.
  3. Claude writes the reasons script from the fact sheet. Every number in what it writes must be in the fact sheet
     (within rounding) or the draft is rejected; one retry names the bad
     numbers, then the fixed template is used instead.
  4. Without ANTHROPIC_API_KEY (or if the API fails) the template is used.

Honesty rules (the same as price_drivers.py, agreed with John 16 Oct 2026):
  - A factor "usually pushes prices up/down" is general knowledge; the price
    moved "because of" a factor is only said where it is MEASURED on our
    real prices (today: the seasonal pattern, price_effect on the card).
  - Estimates and provisional prices are named as such.
  - The forecasts do not use weather, fuel or the exchange rate, so the text
    never says the forecast moved because of one.

Writes outputs/content/script_<date>.md and content_<date>.json (fact sheet, picks, writer, number check). Never fails
the run.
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

MODEL = "claude-opus-5-5"
N_MOVERS = 3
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


def pick(facts, run_date):
    ranked = sorted(facts, key=move_size, reverse=True)
    movers = [f["commodity"] for f in ranked[:N_MOVERS] if move_size(f) >= 0.5]
    order = [c for c in COMMODITIES if c not in movers]
    start = run_date.toordinal() % len(order)
    queue = order[start:] + order[:start]           # today's place in the rotation
    rotating = queue.pop(0)
    while len(movers) < N_MOVERS and queue:         # a quiet day: the next ones in the rotation
        movers.append(queue.pop(0))
    return movers, rotating


def build_facts(run_date):
    day = run_date.strftime("%Y-%m-%d")
    fc_path = os.path.join(FORECAST_DIR, f"forecast_validated_{day}.json")
    dr_path = os.path.join(INTEL_DIR, f"drivers_{day}.json")
    with open(fc_path, encoding="utf-8") as fh:
        forecasts = json.load(fh)
    drivers = None
    if os.path.exists(dr_path):
        with open(dr_path, encoding="utf-8") as fh:
            drivers = json.load(fh)
    else:
        logger.warning(f"  No price-factor file for {day}: content will cover prices and forecasts only")
    master = pd.read_csv(PATHS["master"], usecols=["commodity", "date", "price_ngn_mt", "data_source", "record_type"],
                         low_memory=False)
    master["date"] = pd.to_datetime(master["date"], errors="coerce")
    master["price_ngn_mt"] = pd.to_numeric(master["price_ngn_mt"], errors="coerce")
    master = master.dropna(subset=["date", "price_ngn_mt"])
    facts = [commodity_facts(c, forecasts.get(c), master, drivers, run_date) for c in COMMODITIES]
    movers, rotating = pick(facts, run_date)
    by = {f["commodity"]: f for f in facts}
    chosen = movers + ([rotating] if rotating else [])
    return {"date": run_date.strftime("%d %B %Y"),
            "featured": [dict(by[c], why_featured="one of today's biggest moves" if c in movers
                              else "today's commodity in rotation") for c in chosen],
            "all_commodities": [{k: f.get(k) for k in ("commodity", "latest_real_price", "forecast_1_week",
                                                       "forecast_1_month", "labels") if f.get(k) is not None}
                                for f in facts]}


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

SYSTEM = """You write the daily "why prices are moving" video script for Agrolinking, a Nigerian agricultural
price-intelligence service. The audience is Nigerian farmers, traders, buyers and agribusiness staff on Instagram.
Agrolinking already posts a daily video of the forecast numbers. This script is different: its job is to explain
the REASONS - the factors behind each move - not to read out a list of prices.

You receive a JSON fact sheet built from today's data run. Write one thing, script: a voiceover of about 60
seconds, around 150 spoken words.
- Open with a one-line hook on the biggest move.
- For each featured commodity: one short sentence on the move (the forecast change in forecast_1_week or
  forecast_1_month, or the real price change with its source and week). Then 1-3 sentences on the reasons, from
  its price_factors: what each factor is doing (reading and change) and how it touches this commodity
  (why_it_matters) - for example fuel and transport costs, food inflation, the naira exchange rate, the season,
  the weather and rainy season in its growing areas, the world price. Pick the factors that matter most for
  that commodity; do not list all of them.
- Close with "Follow Agrolinking for tomorrow's prices."
- Plain spoken English, short sentences, no headings, no emoji, no stage directions, no hashtags.

Rules, all strict:
- Use only facts and numbers in the fact sheet. Write numbers in digits, never in words. Do not compute new
  numbers (no new averages, totals or differences); you may round a figure the sheet gives. Keep numbers few.
- Say "forecast" for anything from forecast_1_week / forecast_1_month, and never present it as certain.
- Cause and effect: only say a factor caused or explains a price move when that factor has measured: true and a
  price_effect. For every other factor use wording such as "is pushing up costs", "usually pushes prices up",
  "raises transport costs" or "is one to watch" - never "because of" or "caused by".
- If a commodity has labels (estimate, provisional, shop price, no recent real price), say so briefly.
- If nothing moved, say prices held steady and what the factors are doing; do not invent drama.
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
    """One sentence on the move: the 1-week forecast, else the 1-month one, else a recent real change."""
    for key, when in (("forecast_1_week", "next week"), ("forecast_1_month", "over the next month")):
        ch = (f.get(key) or {}).get("change_pct")
        if ch is not None and abs(ch) >= 0.5:
            return f"{f['commodity']} is forecast to {'rise' if ch > 0 else 'fall'} {abs(ch):.1f}% {when}."
    ch, lr = f.get("real_change_pct"), f.get("latest_real_price") or {}
    if ch is not None and abs(ch) >= 0.5 and lr.get("days_old", 999) <= 21:
        return (f"{f['commodity']} {'rose' if ch > 0 else 'fell'} {abs(ch):.1f}% "
                f"({lr.get('source', 'source not recorded')}, week of {lr.get('week_of')}).")
    return f"{f['commodity']} is holding steady."


REASON_ORDER = ["season", "fuel", "exchange_rate", "inflation", "weather", "world_price", "climate"]


def reason_sentences(f, n=1, used=()):
    """A measured seasonal effect first, then cost factors that are changing (fuel and transport, naira,
    inflation), then the rest. The template keeps it to one reason a commodity to stay near 60 seconds."""
    cards = sorted(f.get("price_factors") or [],
                   key=lambda c: (not c.get("measured"), not c.get("change"),
                                  REASON_ORDER.index(c["factor"]) if c.get("factor") in REASON_ORDER else 99))
    out = []
    for c in cards:
        if len(out) == n:
            break
        if not c.get("reading") or (c.get("factor") in used and not c.get("measured")):
            continue                                # don't repeat the same reason for every commodity
        change = c.get("change") if c.get("factor") != "climate" else None     # climate's "change" is El Nino
        line = c["reading"] + (f", {change[0].lower() + change[1:]}" if change else "")
        if c.get("measured") and c.get("price_effect_text"):
            line += f". {c['price_effect_text']}"
        elif c.get("why_it_matters"):
            line += f". {c['why_it_matters']}"
        out.append(line.rstrip(".") + ".")
        if isinstance(used, set):
            used.add(c.get("factor"))
    return out


def write_with_template(facts):
    script, used = [f"What is moving prices today, {facts['date']}."], set()
    for f in facts["featured"]:
        script.append(move_sentence(f))
        script += reason_sentences(f, used=used) or reason_sentences(f)
        if f.get("labels"):
            script.append(f"Note: {f['labels'][0]}.")
    script.append("Follow Agrolinking for tomorrow's prices.")
    return {"script": " ".join(script)}


# ── 4. Run ───────────────────────────────────────────────────────────────────

def run(run_date, template_only=False):
    day = run_date.strftime("%Y-%m-%d")
    facts = build_facts(run_date)
    logger.info(f"  Featured: {', '.join(f['commodity'] + ' (' + f['why_featured'] + ')' for f in facts['featured'])}")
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
        fh.write(f"# Why prices are moving: video script, {facts['date']}\n\n*About {round(words / 2.5)} seconds "
                 f"({words} words). Featured: {', '.join(f['commodity'] for f in facts['featured'])}. "
                 f"Written by: {writer}.*\n\n{out['script']}\n")
    with open(os.path.join(OUT_DIR, f"content_{day}.json"), "w", encoding="utf-8") as fh:
        json.dump({"date": day, "writer": writer, "claude_not_used_because": None if writer != "template" else why,
                   "featured": [f["commodity"] for f in facts["featured"]],
                   "numbers_not_in_fact_sheet": remaining, "usage": out.get("usage"),
                   "attempts": out.get("attempts"), "facts": facts}, fh, ensure_ascii=False, indent=1)
    logger.success(f"Daily content written ({writer}, script {words} words) -> outputs/content/script_{day}.md")
    return writer, remaining


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--template", action="store_true", help="skip Claude and use the fixed template")
    a = ap.parse_args()
    try:
        run(pd.Timestamp(a.date), a.template)
    except Exception as e:                  # content must never stop the daily run
        logger.error(f"Daily content not written: {e!r}")
