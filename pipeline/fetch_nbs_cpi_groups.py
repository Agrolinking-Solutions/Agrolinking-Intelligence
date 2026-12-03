"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
NBS price groups (monthly, national), for the daily "why the price is moving" script.

Source: National Bureau of Statistics, "CPI and Inflation Report", Table 2
"Composite Consumer Price Index" (Base 2024 = 100), in the Excel file inside
each month's ZIP on the NBS microdata catalog (catalog 154). One file carries
the whole monthly series from January 2023, so each new report replaces it.

Groups kept (index levels; the content step works out the % changes):
  Food, Farm Produce, Imported Food, Energy (fuel for cooking, lighting and
  generators: diesel, kerosene, gas, electricity), Transport, All Items.

Why: NBS's monthly diesel, petrol, food and transport-fare price watches
stopped at May 2026; the CPI report is the NBS series that is still current.

The report comes out mid-month for the month before. The daily run calls this
script; it only downloads when the newest report on the catalog is a month we
don't have yet, so most days it is one small page request.

Writes data/external/nbs_cpi_groups.csv: period, group, index, report, download_url, fetched.
Never fails the run.
Run: python pipeline/fetch_nbs_cpi_groups.py [--zip CPI_<MONTH>_<YEAR>.zip --url <its NBS link>]
"""

import argparse
import io
import os
import re
import sys
import zipfile
from datetime import datetime

import pandas as pd
import requests
from loguru import logger

logger.remove()
logger.add(sys.stdout, format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}", level="INFO")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, "data", "external", "nbs_cpi_groups.csv")
CATALOG = "https://microdata.nigerianstat.gov.ng/index.php/catalog/154/related-materials"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; price-research-bot)"}
GROUPS = {"all items": "All items", "food": "Food", "farm produce": "Farm produce",
          "imported food": "Imported food", "energy": "Energy", "transport": "Transport"}
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december"]
# 'id="1441"> ... October 2026 CPI Report </span> ... href=".../download/1441" ... data-filename="CPI_OCTOBER_2026.zip"'
ENTRY_RE = re.compile(r'id="(\d+)">.{0,400}?\b(' + "|".join(MONTHS) + r')\s+(20\d\d)\s+CPI Report\b'
                      r'.{0,600}?href="([^"]+/download/\1)"[^>]*data-filename="([^"]+\.zip)"', re.I | re.S)


def list_reports(html):
    """Newest first: (period, title, url) for each monthly CPI report ZIP on the catalog page."""
    seen = {}
    for _id, month, year, url, _fn in ENTRY_RE.findall(html):
        period = pd.Timestamp(int(year), MONTHS.index(month.lower()) + 1, 1)
        seen.setdefault(period, (period, f"{month.title()} {year}", url))
    return [seen[p] for p in sorted(seen, reverse=True)]


def month_number(v):
    t = str(v).strip().lower()[:3]
    return next((i + 1 for i, m in enumerate(MONTHS) if m[:3] == t), None)


def parse_groups(xlsx_bytes):
    """Table 2 (Composite CPI, base 2024) -> long table of monthly index levels for GROUPS."""
    sheets = pd.read_excel(io.BytesIO(xlsx_bytes), sheet_name=None, header=None)
    name = next((n for n, df in sheets.items()
                 if str(df.iloc[0, 0]).strip().lower().startswith("table 2 composite consumer price index")
                 and "2024 = 100" in str(df.iloc[0, 0])), None)
    if name is None:
        raise ValueError("no 'Table 2 Composite Consumer Price Index (Base: 2024 = 100)' sheet")
    df = sheets[name]
    head = df.iloc[1].astype(str).str.replace(r"\s+", " ", regex=True).str.strip().str.lower()
    cols = {}
    for key, label in GROUPS.items():
        hit = [c for c in df.columns if head[c] == key]
        if len(hit) != 1:
            raise ValueError(f"column '{key}' not found once in Table 2")
        cols[label] = hit[0]
    rows, year = [], None
    for _, r in df.iloc[2:].iterrows():
        if pd.notna(r[0]) and str(r[0]).strip().isdigit():
            year = int(str(r[0]).strip())
        m = month_number(r[1])
        if year is None or m is None:
            continue
        for label, c in cols.items():
            if pd.notna(r[c]):
                rows.append({"period": f"{year}-{m:02d}-01", "group": label, "index": round(float(r[c]), 4)})
    out = pd.DataFrame(rows)
    # sanity: a layout change should stop here, not reach a video
    if out.empty or out.groupby("group")["period"].nunique().min() < 12:
        raise ValueError("fewer than 12 months for a group in Table 2")
    if not out["index"].between(20, 1000).all():
        raise ValueError("an index value is out of the plausible range")
    if out.duplicated(["period", "group"]).any():
        raise ValueError("a month appears twice in Table 2")
    return out.sort_values(["group", "period"]).reset_index(drop=True)


def xlsx_from_zip(zip_bytes):
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".xlsx") and ".." not in n]
        if not names:
            raise ValueError("no Excel file in the ZIP (PDF only this month)")
        names.sort(key=lambda n: "cpi_1" not in n.lower())          # the tables workbook first
        return z.read(names[0])


def save(table, report, url):
    out = table.assign(report=f"NBS CPI and Inflation Report, {report} (Table 2)", download_url=url,
                       fetched=datetime.now().strftime("%Y-%m-%d"))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    out.to_csv(OUT, index=False)                       # each report carries the full series: replace


def saved_latest():
    if not os.path.exists(OUT):
        return None
    return pd.read_csv(OUT, usecols=["period"])["period"].max()


def run(zip_path=None, url=None):
    if zip_path:
        m = re.search(r"(" + "|".join(MONTHS) + r")[_ ]?(20\d\d)", os.path.basename(zip_path), re.I)
        report = f"{m.group(1).title()} {m.group(2)}" if m else "local file"
        with open(zip_path, "rb") as fh:
            table = parse_groups(xlsx_from_zip(fh.read()))
        save(table, report, url or os.path.basename(zip_path))
        logger.success(f"NBS CPI groups to {table['period'].max()} ({report}) -> {os.path.relpath(OUT, BASE)}")
        return
    reports = list_reports(requests.get(CATALOG, headers=HEADERS, timeout=60).text)
    if not reports:
        logger.warning("  NBS catalog page: no monthly CPI report found (page layout changed or site down)")
        return
    period, report, url = reports[0]
    if saved_latest() == period.strftime("%Y-%m-%d"):
        logger.info(f"  NBS CPI groups: newest report is {report}, already saved")
        return
    table = parse_groups(xlsx_from_zip(requests.get(url, headers=HEADERS, timeout=180).content))
    if table["period"].max() != period.strftime("%Y-%m-%d"):
        raise ValueError(f"catalog says {report} but the table ends at {table['period'].max()}")
    save(table, report, url)
    logger.success(f"NBS CPI groups to {table['period'].max()} ({report}) -> {os.path.relpath(OUT, BASE)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", help="parse a downloaded CPI ZIP instead of fetching")
    ap.add_argument("--url", help="with --zip: the NBS link the ZIP came from, saved as its source")
    a = ap.parse_args()
    try:
        run(a.zip, a.url)
    except Exception as e:                  # a site outage or layout change must not stop the daily run
        logger.error(f"NBS CPI groups not updated: {e!r}")
