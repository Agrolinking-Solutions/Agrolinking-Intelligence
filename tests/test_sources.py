"""
Gap-filling sources (21 Dec 2026): another source fills a commodity's
missing weeks only on its lead source's level, FEWS NET's API carries the
line on only after the lead's latest month, and gap-filler smoothing only
looks at weeks next to each other.
"""

import importlib.util
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(step):
    spec = importlib.util.spec_from_file_location(step, os.path.join(ROOT, "pipeline", f"{step}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ing = load("01_ingest")


def row(commodity, date, price, data_source, source=None):
    return {"commodity": commodity, "date": pd.Timestamp(date), "price_ngn_mt": float(price),
            "data_source": data_source, "source": source or data_source, "notes": ""}


def test_wfp_fills_agricome_gap_on_agricomes_level():
    # WFP ran 10% above Agricome for months; the gap week must not jump 10%
    rows = []
    for m in range(1, 7):
        rows.append(row("Sorghum", f"2026-{m:02d}-05", 300_000, "Agricome"))
        rows.append(row("Sorghum", f"2026-{m:02d}-12", 330_000, "WFP"))
    rows.append(row("Sorghum", "2026-07-13", 341_000, "WFP"))        # Agricome posted nothing in July
    combined = pd.DataFrame(rows)
    chosen = combined[(combined["data_source"] == "Agricome") | (combined["date"] == "2026-07-13")]
    out = ing.level_match(combined, chosen)
    july = out[out["date"] == "2026-07-13"].iloc[0]
    assert july["price_ngn_mt"] == 341_000 * (300_000 / 330_000)
    assert "level-matched to Agricome" in july["notes"]
    assert (out[out["data_source"] == "Agricome"]["price_ngn_mt"] == 300_000).all(), "the lead is never rescaled"


def test_too_few_shared_months_leaves_the_row_and_says_so():
    combined = pd.DataFrame([row("Sorghum", "2026-01-05", 300_000, "Agricome"),
                             row("Sorghum", "2026-01-12", 330_000, "WFP"),
                             row("Sorghum", "2026-02-09", 335_000, "WFP")])
    out = ing.level_match(combined, combined.iloc[[0, 2]])
    feb = out[out["date"] == "2026-02-09"].iloc[0]
    assert feb["price_ngn_mt"] == 335_000 and "not level-matched" in feb["notes"]


def test_fews_api_only_after_the_lead_sources_latest_price():
    api = ing.FEWS_DIRECT_SOURCE + " (monthly, median of 9 markets)"
    combined = pd.DataFrame([row("Beans (white)", "2026-10-12", 900_000, "WFP"),
                             row("Beans (white)", "2026-10-26", 880_000, "FEWS_NET", api),
                             row("Beans (white)", "2026-11-09", 950_000, "WFP_provisional"),
                             row("Beans (white)", "2026-11-30", 840_000, "FEWS_NET", api),
                             row("Rice (foreign)", "2026-10-26", 1_300_000, "FEWS_NET")])   # FAO weekly: untouched
    kept = ing.after_lead_only(combined)
    assert list(kept["date"].dt.strftime("%Y-%m-%d")) == ["2026-10-12", "2026-11-09", "2026-11-30", "2026-10-26"]


def test_fews_fetcher_keeps_wholesale_and_converts_bag_units():
    fews = load("fetch_fews_prices")
    facts = [
        {"product": "Cowpeas (Brown)", "price_type": "Wholesale", "unit": "50_kg", "currency": "NGN",
         "value": 77_950, "period_date": "2026-11-30", "market": "Ibadan, Bodija", "admin_1": "Oyo"},
        {"product": "Cowpeas (Brown)", "price_type": "Wholesale", "unit": "100_kg", "currency": "NGN",
         "value": 76_000, "period_date": "2026-11-30", "market": "Kano, Dawanau", "admin_1": "Kano"},
        {"product": "Cowpeas (Brown)", "price_type": "Retail", "unit": "kg", "currency": "NGN",
         "value": 769, "period_date": "2026-11-30", "market": "Kano, Dawanau", "admin_1": "Kano"},
        {"product": "Bread", "price_type": "Wholesale", "unit": "ea", "currency": "NGN",
         "value": 170, "period_date": "2026-11-30", "market": "Biu", "admin_1": "Borno"},
    ]
    rows = fews.rows_from(facts, "2026-12-21")
    assert [(r["market"], r["price_ngn_mt"]) for r in rows] == [("Ibadan, Bodija", 1_559_000.0),
                                                                ("Kano, Dawanau", 760_000.0)]
    assert fews.rows_from([], "2026-12-21") == []


def test_gap_fill_smoothing_only_uses_neighbouring_weeks():
    # 02_clean's smoothing: 16 Feb sits between 300,000 and 275,000; a fill
    # from January (320,000) is not its neighbour
    dates = pd.to_datetime(["2026-01-19", "2026-02-16", "2026-04-20"])
    df = pd.DataFrame({"date": dates, "price_ngn_mt": [320_000.0, 287_500.0, 335_000.0]})
    run = (df["date"].diff() != pd.Timedelta(weeks=1)).cumsum()
    out = df.groupby(run)["price_ngn_mt"].transform(lambda s: s.rolling(3, min_periods=1, center=True).median())
    assert list(out) == [320_000.0, 287_500.0, 335_000.0]
    src = open(os.path.join(ROOT, "pipeline", "02_clean.py"), encoding="utf-8").read()
    assert 'diff() != pd.Timedelta(weeks=1)' in src, "02_clean must smooth within runs of consecutive weeks"


def test_shop_priced_commodities_take_retail_web_prices_only():
    # beef, goat, dried fish and eggs are priced as shop prices (RETAIL_ONLY)
    p14 = load("14_promote_web_prices")
    base = {"price": 6_100.0, "source_url": "https://example.com/a", "source_date": "2026-12-15",
            "confidence": "medium"}
    when = pd.Timestamp("2026-12-17").date()
    level_reason = lambda c, lvl: p14.evaluate_candidate(dict(base, commodity=c, price_level=lvl),
                                                         None, None, when)[1]
    assert "price level" not in level_reason("Eggs", "retail")
    assert "shop (retail) prices" in level_reason("Eggs", "wholesale")
    assert "wholesale or exchange" in level_reason("Sorghum", "retail")
    assert "price level" not in level_reason("Sorghum", "wholesale")
