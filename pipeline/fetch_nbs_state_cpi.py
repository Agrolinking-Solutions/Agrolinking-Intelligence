"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
NBS state food inflation (monthly), for the daily "why prices are moving" scripts.

Source: National Bureau of Statistics, "CPI and Inflation Report", Table 5
"Combined Urban and Rural State Consumer Price Index" (Base 2024 = 100), in the
Excel file inside each month's ZIP on the NBS microdata catalog (catalog 154).
For every state + FCT it gives food and all-items CPI, the year-on-year change
and the month-on-month change. Real published figures, no estimates.

The report comes out mid-month for the month before. The daily run calls this
script; it only downloads when the newest report on the catalog is a month we
don't have yet, so most days it makes one small page request and stops.

Writes data/external/nbs_state_cpi.csv:
  state, period, food_yoy, food_mom, all_yoy, all_mom, report, download_url, fetched
Never fails the run.
Run: python pipeline/fetch_nbs_state_cpi.py [--zip path/to/CPI_<MONTH>_<YEAR>.zip --url <its NBS link>]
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
OUT = os.path.join(BASE, "data", "external", "nbs_state_cpi.csv")
CATALOG = "https://microdata.nigerianstat.gov.ng/index.php/catalog/154/related-materials"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; price-research-bot)"}
COLUMNS = ["state", "period", "food_yoy", "food_mom", "all_yoy", "all_mom", "report", "download_url", "fetched"]
STATE_NAMES = {"Abuja": "FCT", "Fct": "FCT", "Fct Abuja": "FCT", "Akwa-Ibom": "Akwa Ibom", "Nassarawa": "Nasarawa"}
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


def parse_state_table(xlsx_bytes):
    """Table 5 of the CPI workbook -> one row per state with the annual and monthly food / all-items change."""
    sheets = pd.read_excel(io.BytesIO(xlsx_bytes), sheet_name=None, header=None)
    table = next((df for df in sheets.values()
                  if df.astype(str).apply(lambda c: c.str.contains("State Consumer Price Index", case=False)).any().any()),
                 None)
    if table is None:
        raise ValueError("no 'State Consumer Price Index' table in the workbook")
    head = table.index[table.apply(lambda r: r.astype(str).str.strip().eq("State").any(), axis=1)][0]
    top, sub = table.loc[head - 1].ffill(), table.loc[head]
    state_col = sub[sub.astype(str).str.strip() == "State"].index[0]

    def col(block, kind):
        hit = [c for c in table.columns if str(top[c]).strip().lower() == block and str(sub[c]).strip().lower() == kind]
        if len(hit) != 1:
            raise ValueError(f"column '{block} / {kind}' not found once in the state table")
        return hit[0]

    cols = {"food_yoy": col("annual change", "food"), "all_yoy": col("annual change", "all items"),
            "food_mom": col("monthly change", "food"), "all_mom": col("monthly change", "all items")}
    month_cols = [c for c in table.columns if isinstance(top[c], (pd.Timestamp, datetime))]
    period = pd.Timestamp(max(top[c] for c in month_cols)).to_period("M").to_timestamp()
    rows = []
    for _, r in table.loc[head + 1:].iterrows():
        name = str(r[state_col]).strip()
        if not name or name == "nan" or name.lower().startswith(("note", "source", "nigeria", "national")):
            continue
        rows.append({"state": STATE_NAMES.get(name.title() if name.isupper() else name, name),
                     "period": period.strftime("%Y-%m-%d"),
                     **{k: round(float(r[c]), 2) for k, c in cols.items()}})
    out = pd.DataFrame(rows)
    # sanity: every state once, plausible values - a layout change should stop here, not reach a video
    if len(out) != 37 or out["state"].duplicated().any():
        raise ValueError(f"expected 36 states + FCT once each, got {len(out)} rows")
    if not out[["food_yoy", "all_yoy"]].abs().lt(200).all().all() or not out[["food_mom", "all_mom"]].abs().lt(60).all().all():
        raise ValueError("a state value is out of the plausible range")
    return out


def xlsx_from_zip(zip_bytes):
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".xlsx") and ".." not in n]
        if not names:
            raise ValueError("no Excel file in the ZIP (PDF only this month)")
        names.sort(key=lambda n: "cpi_1" not in n.lower())          # the tables workbook first
        return z.read(names[0])


def load_existing():
    if os.path.exists(OUT):
        return pd.read_csv(OUT, dtype={"state": str, "period": str, "report": str, "download_url": str, "fetched": str})
    return pd.DataFrame(columns=COLUMNS)


def save(new, report, url):
    new = new.assign(report=f"NBS CPI and Inflation Report, {report} (Table 5, state CPI)",
                     download_url=url, fetched=datetime.now().strftime("%Y-%m-%d"))
    old = load_existing()
    old = old[old["period"] != new["period"].iloc[0]] if len(old) else old
    frames = [f for f in (old, new[COLUMNS]) if len(f)]
    allrows = pd.concat(frames, ignore_index=True).sort_values(["period", "state"])
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    allrows.to_csv(OUT, index=False)
    return allrows


def run(zip_path=None, url=None):
    if zip_path:
        with open(zip_path, "rb") as fh:
            m = re.search(r"(" + "|".join(MONTHS) + r")[_ ]?(20\d\d)", os.path.basename(zip_path), re.I)
            report = f"{m.group(1).title()} {m.group(2)}" if m else "local file"
            table = parse_state_table(xlsx_from_zip(fh.read()))
        save(table, report, url or os.path.basename(zip_path))
        logger.success(f"NBS state CPI {report}: {len(table)} states -> {os.path.relpath(OUT, BASE)}")
        return
    html = requests.get(CATALOG, headers=HEADERS, timeout=60).text
    reports = list_reports(html)
    if not reports:
        logger.warning("  NBS catalog page: no monthly CPI report found (page layout changed or site down)")
        return
    have = set(load_existing()["period"])
    period, report, url = reports[0]
    if period.strftime("%Y-%m-%d") in have:
        logger.info(f"  NBS state CPI: newest report is {report}, already saved")
        return
    zbytes = requests.get(url, headers=HEADERS, timeout=180).content
    table = parse_state_table(xlsx_from_zip(zbytes))
    if table["period"].iloc[0] != period.strftime("%Y-%m-%d"):
        raise ValueError(f"catalog says {report} but the table is for {table['period'].iloc[0]}")
    save(table, report, url)
    logger.success(f"NBS state CPI {report}: {len(table)} states -> {os.path.relpath(OUT, BASE)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", help="parse a downloaded CPI ZIP instead of fetching")
    ap.add_argument("--url", help="with --zip: the NBS link the ZIP came from, saved as its source")
    a = ap.parse_args()
    try:
        run(a.zip, a.url)
    except Exception as e:                  # a site outage or layout change must not stop the daily run
        logger.error(f"NBS state CPI not updated: {e!r}")
