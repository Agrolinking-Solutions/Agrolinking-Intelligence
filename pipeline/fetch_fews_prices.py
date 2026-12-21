"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Nigerian wholesale prices straight from FEWS NET's data API

FEWS NET collects weekly market prices in Nigeria and publishes each month's
average on its public data API (fdw.fews.net, data_usage_policy "Public").
FAO's copy (fetch_fao_prices.py) runs weeks behind: on 21 Dec 2026 FAO's
FEWS NET series ended 28 Oct 2026 while the API already had November 2026,
three weeks before WFP's next monthly file.

Saves every month's WHOLESALE price for the products below, per market, to
data/raw/fews_prices.csv (rewritten each run - FEWS NET revises recent
months). 01_ingest.py turns it into one national price per month (median of
the markets reporting, per kg) and uses it only after a commodity's own
source's latest price, put on that source's level first (LEVEL_MATCH).

Never fails the pipeline: on any error the existing file is kept.
Run: python pipeline/fetch_fews_prices.py
"""

import os, sys, csv
from datetime import datetime, timezone

import requests
from loguru import logger

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")

BASE     = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PATH = os.path.join(BASE, "data", "raw", "fews_prices.csv")
API      = "https://fdw.fews.net/api/marketpricefacts/"
HEADERS  = {"User-Agent": "Agrolinking-Intelligence/1.0 (daily price reader; https://pis.agrolinking.com)"}
SINCE    = "2023-01-01"     # enough shared months with WFP/Agricome to put the two on one level

# FEWS NET product (wholesale) -> our commodity
WANTED = {
    "Cowpeas (White)":     "Beans (white)",
    "Cowpeas (Brown)":     "Beans (red)",
    "Rice (Milled)":       "Rice (local)",
    "Rice (5% Broken)":    "Rice (foreign)",
    "Sorghum (White)":     "Sorghum",
    "Maize Grain (White)": "Maize (white)",
}
UNIT_KG = {"kg": 1.0, "50_kg": 50.0, "100_kg": 100.0}
COLUMNS = ["date", "our_commodity", "product", "market", "admin_1", "unit", "price_value",
           "price_ngn_mt", "status", "retrieved_on"]


def rows_from(facts, today):
    """Our rows from the API's records: wholesale, wanted products, known units, NGN."""
    out = []
    for f in facts:
        ours, kg = WANTED.get(f.get("product")), UNIT_KG.get(f.get("unit"))
        value = f.get("value")
        if (f.get("price_type") != "Wholesale" or ours is None or kg is None
                or f.get("currency") != "NGN" or value in (None, "") or float(value) <= 0):
            continue
        out.append({"date": f["period_date"], "our_commodity": ours, "product": f["product"],
                    "market": f.get("market"), "admin_1": f.get("admin_1"), "unit": f["unit"],
                    "price_value": float(value), "price_ngn_mt": round(float(value) / kg * 1000, 2),
                    "status": f.get("collection_status"), "retrieved_on": today})
    return sorted(out, key=lambda r: (r["our_commodity"], r["date"], r["market"] or ""))


def main():
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        r = requests.get(API, params={"country_code": "NG", "start_date": SINCE, "format": "json"},
                         headers=HEADERS, timeout=120)
        r.raise_for_status()
        facts = r.json()
        facts = facts.get("results", facts) if isinstance(facts, dict) else facts
    except Exception as e:      # network, HTTP or JSON error: keep yesterday's file
        logger.warning(f"FEWS NET API not read ({e}) - keeping {OUT_PATH}")
        return 0
    rows = rows_from(facts, today)
    if not rows:
        logger.warning("FEWS NET API returned no usable wholesale prices - keeping the existing file")
        return 0
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    latest = max(r["date"] for r in rows)
    logger.success(f"FEWS NET: {len(rows):,} wholesale prices saved, latest month {latest[:7]} -> {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
