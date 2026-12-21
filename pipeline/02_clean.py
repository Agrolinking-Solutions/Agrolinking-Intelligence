"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Pipeline Step 2: Data Cleaning — Rewritten to fix IQR contamination bug.

Key rules:
- Real sources (Agricome, WFP, Agrolinking_primary) are NEVER modified.
- IQR runs only on synthetic/interpolated rows, within their own price regime.
- Smoothing only on synthetic/interpolated rows.
- Gap-fill only within the real data window (not extending beyond it).
"""
import os, sys, warnings
import pandas as pd
import numpy as np
from loguru import logger
warnings.filterwarnings("ignore")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import (PATHS, COMMODITIES, REAL_SOURCES, SIBLING_PRICES, SIBLING_SOURCE,
                             SIBLING_AFTER_DAYS, RETAIL_ONLY)

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")

# Web_search = web prices that passed 14_promote_web_prices.py's checks
# (only ever fills commodities whose Agricome/WFP price has gone stale).
# Rows that cleaning treats as fixed points (never purged, smoothed or
# outlier-replaced, and used to interpolate gaps): real prices plus World Bank
# estimates. Estimates only fill time not covered by Agricome/WFP data — see
# the step that drops them where real coverage exists.
ESTIMATE_SOURCES = {"WB_RTP_estimate"}
# (sibling estimates are anchors too, but only ever fill weeks without a
# recent real price of the commodity's own - add_sibling_estimates)
ANCHOR_SOURCES = REAL_SOURCES | ESTIMATE_SOURCES | {SIBLING_SOURCE}


def add_sibling_estimates(df):
    """
    Weekly estimates for SIBLING_PRICES commodities (config/settings.py): the
    sibling's real price x their measured ratio, for weeks when the
    commodity's own latest real price is more than SIBLING_AFTER_DAYS old
    (never before its first one, unless it has none). Rebuilt on every run. The commodity's other non-real rows
    in those weeks give way: yellow maize's World Bank proxy (white x 1.0777,
    World Bank's own maize model) ran ~40% above real maize prices - 691K in
    Jul 2026 when white maize traded at 377K (FEWS NET).
    """
    df = df[df["data_source"] != SIBLING_SOURCE].reset_index(drop=True)
    real = df["data_source"].isin(REAL_SOURCES) & df["price_ngn_mt"].gt(0)
    added = []
    for commodity, (sibling, ratio) in SIBLING_PRICES.items():
        own = np.sort(df.loc[(df["commodity"] == commodity) & real, "date"].unique())

        def own_before(dates):
            """The commodity's latest real date on or before each date (NaT if none)."""
            if len(own) == 0:
                return pd.Series(pd.NaT, index=dates.index, dtype="datetime64[ns]")
            i = np.searchsorted(own, dates.values, side="right") - 1
            return pd.Series(np.where(i >= 0, own[np.maximum(i, 0)], np.datetime64("NaT")), index=dates.index)

        def uncovered(dates):
            """Weeks without a recent own real price - after the first one, if any (no invented past)."""
            last = own_before(dates)
            return (last.isna() & (len(own) == 0)) | ((dates - last).dt.days > SIBLING_AFTER_DAYS)

        sib = df[(df["commodity"] == sibling) & real]
        sib = sib[uncovered(sib["date"])]
        if sib.empty:
            continue
        rows = sib.copy()
        rows["commodity"] = commodity
        rows["price_ngn_mt"] = sib["price_ngn_mt"] * ratio
        rows["notes"] = [f"Estimate: {sibling} real price {p:,.0f} ({src}, {d:%Y-%m-%d}) x {ratio} - "
                         + (f"no real {commodity} price since {o:%Y-%m-%d}" if pd.notna(o)
                            else f"no real {commodity} price")
                         for p, src, d, o in zip(sib["price_ngn_mt"], sib["data_source"], sib["date"],
                                                 own_before(sib["date"]))]
        rows["source"] = f"{sibling} x {ratio}"
        rows["data_source"] = SIBLING_SOURCE
        rows["record_type"] = "historical"
        rows["is_validated"] = False
        mine = df[(df["commodity"] == commodity) & ~df["data_source"].isin(REAL_SOURCES)
                  & (df["record_type"] != "forecast")
                  & (df["date"] >= rows["date"].min()) & (df["date"] <= rows["date"].max())]
        gives_way = mine.index[uncovered(mine["date"])]
        df = df.drop(index=gives_way)
        added.append(rows)
        logger.info(f"  {commodity}: {len(rows)} weekly estimates from {sibling} x {ratio} "
                    f"({rows['date'].min().date()} -> {rows['date'].max().date()}; "
                    f"replaced {len(gives_way)} other non-real rows)")
    return pd.concat([df] + added, ignore_index=True) if added else df

HARD_BOUNDS = {
    "Sorghum":       {"floor":50_000,    "ceil":1_000_000},
    # Ceilings were 600K, below today's real-ish level (web 700K, Oct 2026;
    # World Bank estimate 641K, Jul 2026), so valid estimates were being
    # treated as outliers and replaced. 1.5M still catches unit errors.
    "Maize (white)": {"floor":20_000,    "ceil":1_500_000},
    "Maize (yellow)":{"floor":20_000,    "ceil":1_500_000},
    "Beans (white)": {"floor":100_000,   "ceil":2_000_000},
    "Beans (red)":   {"floor":100_000,   "ceil":2_500_000},
    "Ginger":        {"floor":1_000_000, "ceil":50_000_000},
    "Cocoa":         {"floor":500_000,   "ceil":30_000_000},
    "Hibiscus":      {"floor":200_000,   "ceil":10_000_000},
    "Sesame":        {"floor":150_000,   "ceil":5_000_000},
    "Soybeans":      {"floor":50_000,    "ceil":3_000_000},
    "Cashew Nuts":   {"floor":200_000,   "ceil":8_000_000},
    "Wheat":         {"floor":300_000,   "ceil":2_000_000},
}

def run_cleaning():
    logger.info("=" * 60)
    logger.info("STEP 2 — DATA CLEANING & STANDARDIZATION")
    logger.info("=" * 60)

    df = pd.read_csv(PATHS["master"], parse_dates=["date"])
    logger.success(f"Loaded: {len(df):,} rows | {df['commodity'].nunique()} commodities")

    df["date"] = pd.to_datetime(df["date"])
    df["date"] = df["date"] - pd.to_timedelta(df["date"].dt.dayofweek, unit="D")
    df["outlier_flag"]   = df.get("outlier_flag", False).fillna(False).astype(bool)
    df["outlier_reason"] = df.get("outlier_reason", "").fillna("")

    # Dedup
    before = len(df)
    df = df.drop_duplicates(subset=["commodity","date"], keep="first")
    removed = before - len(df)
    logger.info(f"  Duplicates removed: {removed}" if removed else "  No duplicates found")

    df = add_sibling_estimates(df).sort_values(["commodity", "date"]).reset_index(drop=True)

    # Estimates only fill time NOT covered by observed prices: drop any
    # estimate dated on or before the commodity's last Agricome/WFP/primary
    # price, or within ESTIMATE_SUPERSEDE_DAYS after it. Found when WFP's real
    # livestock prices (to Jun 2026) were ingested: the World Bank estimates
    # for Jun-Jul sat 16-32% below them, so following straight on from real
    # data they'd drag the series down. Estimates stay only where real data
    # has been missing for a long time (Maize/Rice since Jan 2023).
    ESTIMATE_SUPERSEDE_DAYS = 120
    hq_sources = REAL_SOURCES - {"Web_search"}
    dropped_est = 0
    for commodity in COMMODITIES:
        hq_dates = df.loc[(df["commodity"] == commodity) & df["data_source"].isin(hq_sources), "date"]
        if hq_dates.empty:
            continue
        mask = ((df["commodity"] == commodity) & df["data_source"].isin(ESTIMATE_SOURCES)
                & (df["date"] <= hq_dates.max() + pd.Timedelta(days=ESTIMATE_SUPERSEDE_DAYS)))
        dropped_est += int(mask.sum())
        df = df[~mask]
    if dropped_est:
        logger.info(f"  Estimates superseded by real prices: {dropped_est} row(s) dropped")

    # ── PERMANENT CONTAMINATION FIX ──────────────────────────────────────────
    # Every time a commodity's real data (Agricome/WFP/Agrolinking_primary)
    # advances to a new, more recent date, any OLD "Interpolated" rows sitting
    # inside the real-data window are stale leftovers from a previous run's
    # gap-fill against an older, shorter real range. If left in place, the
    # gap-fill below only fills genuinely MISSING dates — it never refreshes
    # dates that already have a (now-outdated) interpolated row sitting there.
    # That produces a zigzag: real anchors on one path, stale interpolated
    # rows on a completely different, disconnected path, for the same weeks.
    # This is exactly what happened to Maize, then recurred for Sorghum and
    # Beans the moment their real anchor advanced via the WFP refresh.
    #
    # Fix: on every run, purge ALL "Interpolated" rows that fall inside the
    # CURRENT real-data window for each commodity, then let gap-fill below
    # regenerate them fresh from the current real anchors. Real rows are
    # never touched. This is cheap (gap-fill already runs every time) and
    # makes the pipeline self-healing — no manual per-commodity rescue
    # script needed ever again.
    # This also had a real gap: it only purged data_source == "Interpolated",
    # but "Bridge" (and potentially other synthetic filler tags) sitting
    # inside the real window cause the exact same contamination. Broadened
    # to purge ANY non-real-source row inside the real window, not just one
    # specific tag name.
    logger.info("  Purging stale non-real rows inside the current real-data window...")
    total_purged = 0
    for commodity in COMMODITIES:
        sub = df[df["commodity"] == commodity]
        real_sub = sub[sub["data_source"].isin(ANCHOR_SOURCES)]
        if len(real_sub) < 2:
            continue
        real_start, real_end = real_sub["date"].min(), real_sub["date"].max()
        purge_mask = (
            (df["commodity"] == commodity) &
            (df["date"] >= real_start) &
            (df["date"] <= real_end) &
            (~df["data_source"].isin(ANCHOR_SOURCES))
        )
        n = purge_mask.sum()
        if n:
            total_purged += n
            purged_sources = df.loc[purge_mask, "data_source"].value_counts().to_dict()
            logger.debug(f"    {commodity}: purged {n} stale row(s) {purged_sources} "
                         f"inside real window [{real_start.date()} -> {real_end.date()}]")
            df = df[~purge_mask]
    logger.info(f"  Total stale non-real rows purged: {total_purged}")

    # Interpolated rows only ever belong BETWEEN two real prices. Any after
    # the last real price were drawn toward a real point that no longer
    # exists (e.g. a web-sourced price later removed from web_prices.csv),
    # so they'd keep pulling the series toward a number we've withdrawn.
    # Same before the first: WFP's mis-dated Jan 2016 month (01_ingest
    # WFP_MISDATED) left eggs "N5,800" in early 2016, drawn from N6,200
    # towards the real N957 of July.
    orphaned = 0
    for commodity in COMMODITIES:
        real_dates = df.loc[(df["commodity"] == commodity) & df["data_source"].isin(ANCHOR_SOURCES), "date"]
        if real_dates.empty:
            continue
        mask = ((df["commodity"] == commodity) & (df["data_source"] == "Interpolated")
                & ((df["date"] > real_dates.max()) | (df["date"] < real_dates.min())))
        if mask.any():
            orphaned += int(mask.sum())
            df = df[~mask]
    if orphaned:
        logger.info(f"  Removed {orphaned} interpolated row(s) outside the first-to-last real price")

    # Redraw saved daily estimates (validated_actual) that sit between the
    # last real price and the newest estimate. They were made before that
    # real price was known — WFP publishes ~4 weeks late — so they can be far
    # off it. Found 2026-10-12: Fish (dried) history read 2.40M (WFP, Sep 14),
    # then 1.19M for three weeks of old estimates, then 2.35M once the real
    # price was used. The newest estimate is kept as the end point (it's the
    # forecast anchor); the ones in between become a straight line.
    redrawn = 0
    for commodity in COMMODITIES:
        sub = df[df["commodity"] == commodity]
        anchors = sub[sub["data_source"].isin(ANCHOR_SOURCES) & sub["price_ngn_mt"].notna()]
        est = sub[(sub["record_type"] == "validated_actual") & sub["price_ngn_mt"].notna()].sort_values("date")
        if anchors.empty or est.empty:
            continue
        a_date = anchors["date"].max()
        a_price = float(anchors.loc[anchors["date"] == a_date, "price_ngn_mt"].iloc[-1])
        after = est[est["date"] > a_date]
        if len(after) < 2:
            continue
        end_date = after["date"].max()
        end_price = float(after.loc[after["date"] == end_date, "price_ngn_mt"].iloc[-1])
        mid = after[after["date"] < end_date]
        frac = (mid["date"] - a_date).dt.days / (end_date - a_date).days
        new = (a_price + (end_price - a_price) * frac).round(2)
        redrawn += int(((new - mid["price_ngn_mt"]).abs() / mid["price_ngn_mt"] > 0.005).sum())
        df.loc[mid.index, "price_ngn_mt"] = new.values
    if redrawn:
        logger.info(f"  Redrew {redrawn} saved estimate(s) between the last real price and the newest estimate")

    # Hard bounds — synthetic only
    hard_flagged = 0
    for commodity, bounds in HARD_BOUNDS.items():
        mask = (
            (df["commodity"]==commodity) &
            (~df["data_source"].isin(ANCHOR_SOURCES)) &
            (~df["outlier_flag"]) &
            ((df["price_ngn_mt"]<bounds["floor"]) | (df["price_ngn_mt"]>bounds["ceil"]))
        )
        if mask.sum():
            df.loc[mask,"outlier_flag"] = True
            df.loc[mask,"outlier_reason"] = "Hard bound violation (synthetic)"
            hard_flagged += mask.sum()
    logger.info(f"  Hard-bound outliers flagged: {hard_flagged} (synthetic rows only)")

    # IQR — synthetic only, within their own price regime
    logger.info("  Running IQR outlier detection (synthetic rows only, k=3.0)...")
    iqr_total = 0
    for commodity in COMMODITIES:
        synthetic_mask = (
            (df["commodity"]==commodity) &
            (~df["outlier_flag"]) &
            (~df["data_source"].isin(ANCHOR_SOURCES))
        )
        prices = df.loc[synthetic_mask,"price_ngn_mt"].dropna()
        if len(prices)<10: continue
        q1,q3 = prices.quantile(0.25), prices.quantile(0.75)
        iqr = q3-q1
        if iqr<=0: continue
        k = 3.0
        flag = synthetic_mask & (
            (df["price_ngn_mt"]<q1-k*iqr) | (df["price_ngn_mt"]>q3+k*iqr)
        )
        if flag.sum():
            df.loc[flag,"outlier_flag"] = True
            df.loc[flag,"outlier_reason"] = "IQR outlier (synthetic)"
            iqr_total += flag.sum()
            logger.debug(f"    {commodity}: {flag.sum()} IQR outlier(s) in synthetic data")
    logger.info(f"  IQR outliers flagged: {iqr_total}")

    # Replace outlier prices — synthetic only
    logger.info("  Replacing outlier prices with interpolated values...")
    fixed = 0
    for commodity in COMMODITIES:
        mask = (df["commodity"]==commodity) & df["outlier_flag"]
        if mask.sum()==0: continue
        df.loc[mask,"price_ngn_mt"] = np.nan
        idx = df["commodity"]==commodity
        df.loc[idx,"price_ngn_mt"] = (
            df.loc[idx,"price_ngn_mt"]
            .interpolate(method="linear",limit_direction="both")
            .ffill().bfill()
        )
        fixed += mask.sum()
    logger.info(f"  Outlier prices fixed: {fixed}")

    # Gap fill — within real data window only
    logger.info("  Filling weekly date gaps...")
    total_gaps = 0
    new_rows = []
    for commodity in COMMODITIES:
        sub      = df[df["commodity"]==commodity].sort_values("date")
        real_sub = sub[sub["data_source"].isin(ANCHOR_SOURCES)]
        if len(real_sub)<2: continue
        real_start, real_end = real_sub["date"].min(), real_sub["date"].max()
        expected = pd.date_range(real_start, real_end, freq="W-MON")
        existing = set(sub["date"].values)
        missing  = [d for d in expected if d not in existing]
        if missing:
            total_gaps += len(missing)
            logger.debug(f"    {commodity}: {len(missing)} gap(s) filled")
            for d in missing:
                new_rows.append({
                    "commodity":commodity,"date":d,"price_ngn_mt":np.nan,
                    "currency":"NGN","unit":"NGN/MT","source":"Gap-filled",
                    # the commodity's price basis: shop prices for RETAIL_ONLY
                    "market_type":"retail" if commodity in RETAIL_ONLY else "wholesale","region":"National",
                    "fx_rate":np.nan,"rainfall_index":np.nan,
                    "data_quality_score":0.60,"is_validated":False,
                    "notes":"Weekly gap-fill","data_source":"Interpolated",
                    "record_type":"historical","outlier_flag":False,
                    "outlier_reason":"","price_raw_ngn_mt":np.nan,
                })
    if new_rows:
        gap_df = pd.DataFrame(new_rows)
        df = pd.concat([df,gap_df],ignore_index=True)
        df = df.sort_values(["commodity","date"]).reset_index(drop=True)
        for commodity in COMMODITIES:
            mask = df["commodity"]==commodity
            df.loc[mask,"price_ngn_mt"] = (
                df.loc[mask,"price_ngn_mt"]
                .interpolate(method="linear",limit_direction="both")
                .ffill().bfill()
            )
    logger.info(f"  Total weekly gaps filled: {total_gaps}")

    # Selective smoothing — synthetic/interpolated only
    logger.info("  Applying selective smoothing (real data preserved)...")
    for commodity in COMMODITIES:
        # Gap-filler rows only. Saved daily estimates (validated_actual) and
        # forecast rows were being smoothed too, which moved the newest
        # estimate - the forecast's starting point - toward its neighbours.
        mask = (
            (df["commodity"]==commodity) &
            (~df["data_source"].isin(ANCHOR_SOURCES)) &
            (df["record_type"]=="historical")
        )
        if mask.sum()<3: continue
        # Only across weeks that follow each other. Rolling over every
        # gap-filler row at once took "neighbours" from months away: Sorghum's
        # 16 Feb 2026 fill (between 300,000 and 275,000) came out 320,000,
        # the 19 Jan fill's value (21 Dec 2026).
        rows = df.loc[mask].sort_values("date")
        run  = (rows["date"].diff() != pd.Timedelta(weeks=1)).cumsum()
        df.loc[rows.index,"price_ngn_mt"] = (
            rows.groupby(run)["price_ngn_mt"]
            .transform(lambda s: s.rolling(window=3,min_periods=1,center=True).median())
        )

    df = df.sort_values(["commodity","date"]).reset_index(drop=True)
    df.to_csv(PATHS["master"],index=False)
    logger.success(f"Clean master saved: {len(df):,} rows → {PATHS['master']}")

    logger.info("\n  CLEAN DATA SUMMARY:")
    for commodity in COMMODITIES:
        sub = df[(df["commodity"]==commodity)&(df["record_type"]=="historical")]
        if len(sub)==0: continue
        real = sub[sub["data_source"].isin(ANCHOR_SOURCES)]
        logger.info(
            f"    {commodity:<20} {len(sub):>5} hist rows | "
            f"₦{sub['price_ngn_mt'].min():>12,.0f} – "
            f"₦{sub['price_ngn_mt'].max():>12,.0f}/MT | "
            f"real: {len(real)}"
        )
    logger.success("CLEANING COMPLETE")
    return df

if __name__ == "__main__":
    run_cleaning()