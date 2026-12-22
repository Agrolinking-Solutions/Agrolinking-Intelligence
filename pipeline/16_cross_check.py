"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Daily price cross-check: do independent web prices agree with our prices?

Every commodity on the platform is priced at WHOLESALE, in Naira per tonne
(Eggs: per crate of 30). Our price comes from Agricome, WFP or Agrolinking
field data. This step compares it with the wholesale and exchange prices the
web search found recently (one per website, its latest), and flags the
commodities where they disagree so a person checks them before customers do.

  agree         web prices within CHECK_ABOVE of ours
  check         CHECK_ABOVE to DISAGREE_ABOVE apart
  disagree      more than DISAGREE_ABOVE apart
  no web price  no usable wholesale/exchange web price found recently
  our price is old  our latest real price is older than MAX_SOURCE_AGE_DAYS,
                so there is nothing current to compare (web prices still listed)

Web prices only count if the model gave medium or high confidence, named a
URL, and the source date parses and is at most MAX_SOURCE_AGE_DAYS old.
A report reprinted on another website counts once (same article name or same
price and date), and a web price dated more than OLDER_THAN_OURS_DAYS before
our latest real price is listed but not compared (cross-check issue #22).
Retail and unlabelled web prices are listed for context but not compared;
so are pages a person found to be shop prices (web_sources_levels.csv).
Prices a person withdrew after review (web_prices_withdrawn.csv, matched as
in 14_promote_web_prices) are left out entirely: the withdrawn N1.00M
imported rice price kept showing as "-29%" for a week after 10 Nov 2026.
AFEX exchange prices (data/raw/afex_prices.csv, read daily from Mansa Markets
by fetch_afex_prices.py) are always included as one more website.

Writes outputs/logs/price_crosscheck.json (served by the API at /crosscheck).
Never blocks the pipeline; skips cleanly with no database.

Run: python pipeline/16_cross_check.py
"""

import os, sys, json, importlib.util
from datetime import datetime, timezone, timedelta
from statistics import median

import pandas as pd
from loguru import logger

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, WFP_NAME_MAP, READ_DIRECTLY
from pipeline.pg_commodities import ensure_web_estimates_schema
from pipeline.page_dates import fetch_page_dates, confirm_source_date

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")

# Reuse the promotion step's date parsing and website naming, so "a usable
# source date" means the same thing in both places.
_spec = importlib.util.spec_from_file_location(
    "promote_web_prices", os.path.join(os.path.dirname(os.path.abspath(__file__)), "14_promote_web_prices.py"))
_promote = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_promote)
parse_source_date, source_site = _promote.parse_source_date, _promote.source_site
load_blocked_sites = _promote.load_blocked_sites
drop_reprints = _promote.drop_reprints

# Our price = the latest REAL price the platform holds (what it validates
# forecasts against), including web prices already promoted by step 14.
PARTNER_SOURCES     = {"Agricome": "Agricome", "WFP": "WFP", "WFP_provisional": "WFP (provisional month)",
                       "Agrolinking_primary": "Agrolinking field data",
                       "AFEX": "AFEX exchange", "FEWS_NET": "FEWS NET market monitor",
                       "Web_search": "a web price accepted earlier"}
COMPARE_LEVELS      = {"wholesale", "exchange"}
ACCEPT_CONFIDENCE   = {"high", "medium"}
LOOKBACK_DAYS       = 14     # web searches from the last two weeks
MAX_SOURCE_AGE_DAYS = 45     # a web source older than this is not current
CHECK_ABOVE         = 0.15
DISAGREE_ABOVE      = 0.30
OLDER_THAN_OURS_DAYS = 14    # a web price this much older than our latest real price is listed, not compared
OUT_PATH            = os.path.join(PATHS["logs_dir"], "price_crosscheck.json")
BASIS               = "Wholesale, NGN per tonne (Eggs: NGN per crate of 30)"


def wfp_coverage():
    """{our commodity: 'Borno, Yobe, Adamawa'} - states in WFP's latest month per commodity."""
    try:
        w = pd.read_csv(PATHS["raw_wfp"], low_memory=False)
        w = w[w["date"].astype(str).str[:1].str.isdigit()].copy()
        w["date"] = pd.to_datetime(w["date"])
        w["ours"] = w["commodity"].map(WFP_NAME_MAP)
        recent = w[w["date"] >= w["date"].max() - pd.Timedelta(days=120)]
        return {c: ", ".join(sorted(g["admin1"].dropna().unique())) for c, g in recent.groupby("ours")}
    except Exception as e:
        logger.warning(f"  could not read WFP market coverage: {e}")
        return {}


def our_prices(master, coverage):
    """Latest real price per commodity, with what kind of price it is."""
    out = {}
    real = master[master["data_source"].isin(PARTNER_SOURCES)].sort_values("date")
    for c in COMMODITIES:
        sub = real[real["commodity"] == c]
        if sub.empty:
            out[c] = None
            continue
        r = sub.iloc[-1]
        notes = str(r.get("notes") or "")
        if "wholesale-equivalent" in notes:
            level = "wholesale-equivalent"
        elif str(r.get("market_type") or "").lower() == "retail":
            level = "retail"
        else:
            level = "wholesale"
        where = PARTNER_SOURCES[r["data_source"]]
        if r["data_source"] in ("WFP", "WFP_provisional") and coverage.get(c):
            where = f"WFP markets in {coverage[c]}" + (
                " (provisional month)" if r["data_source"] == "WFP_provisional" else "")
        out[c] = {"price": float(r["price_ngn_mt"]), "date": r["date"].date(),
                  "source": r["data_source"], "level": level, "coverage": where}
    return out


def usable(cand, today):
    """(ok, source_date) - medium+ confidence, a URL, and a recent parseable date."""
    if not cand.get("price") or cand["price"] <= 0:
        return False, None
    if str(cand.get("confidence") or "").strip().lower() not in ACCEPT_CONFIDENCE:
        return False, None
    if not (cand.get("source_url") or "").strip():
        return False, None
    sd = parse_source_date(cand.get("source_date"))
    if sd is None or sd > today or (today - sd).days > MAX_SOURCE_AGE_DAYS:
        return False, sd
    return True, sd


AFEX_PATH = os.path.join(os.path.dirname(PATHS["master"]), "..", "raw", "afex_prices.csv")
AFEX_NOTES = {
    "maize":  "AFEX's maize is white maize (Mansa Markets, 3 Nov 2026); no delivery location is given.",
    "ginger": "AFEX ginger is a different grade (fresh or unsplit) from Agricome's dried split ginger, "
              "so it is listed for reference but not compared.",
}
# AFEX's price = the median of its last AFEX_DAYS trading days (afex_median.py,
# shared with 01_ingest.py): one day's figure swings. Products that differ from
# ours (AFEX_DIFFERENT_GRADE) or look wrong (AFEX_SUSPECT) are listed, not compared.
from pipeline.afex_median import (afex_median, unchanged_run, AFEX_DAYS, FROZEN_DAYS,
                                  AFEX_DIFFERENT_GRADE, AFEX_SUSPECT)


def afex_candidates(path=AFEX_PATH):
    """AFEX exchange price per Mansa commodity - the median of its last AFEX_DAYS trading days -
    as candidates for each mapped commodity."""
    from pipeline.fetch_afex_prices import MANSA_TO_OURS
    if not os.path.exists(path):
        return []
    df = pd.read_csv(path)
    df = df[df["price_type"] == "exchange"].drop_duplicates(["mansa_commodity", "as_of_date"], keep="last")
    df = df.sort_values("as_of_date")
    out = []
    for slug, g in df.groupby("mansa_commodity"):
        r = g.iloc[-1]
        price, n_days = afex_median(g, pd.to_datetime(g["as_of_date"]).max())
        # a price frozen for FROZEN_DAYS trading days is listed, not compared (afex_median.py)
        run, since = unchanged_run(g)
        frozen = run >= FROZEN_DAYS
        level = ("exchange, different grade" if slug in AFEX_DIFFERENT_GRADE
                 else "exchange, suspect" if slug in AFEX_SUSPECT
                 else "exchange, unchanged" if frozen else "exchange")
        note = AFEX_NOTES.get(slug) or AFEX_SUSPECT.get(slug)
        if frozen:
            note = ((note + " ") if note else "") + (
                f"AFEX's {slug} price has not changed in {run} trading days (since {since}), although the "
                f"page says it updates daily - likely a standing listing, so it is listed but not compared.")
        for ours in MANSA_TO_OURS.get(slug, []):
            out.append({"commodity": ours, "query_date": r["as_of_date"], "price": price,
                        "afex_days": n_days,
                        "source_url": r["url"], "source_date": r["as_of_date"], "confidence": "high",
                        "price_level": level,
                        "market_location": "national (AFEX exchange)",
                        "note": note, "is_afex": True})
    return out


def latest_per_site(cands):
    best = {}
    for c in cands:
        site = source_site(c["source_url"])
        if site not in best or (c["_sd"], str(c["query_date"])) > (best[site]["_sd"], str(best[site]["query_date"])):
            best[site] = c
    return list(best.values())


def status_for(gap):
    a = abs(gap)
    return "agree" if a <= CHECK_ABOVE else ("check" if a <= DISAGREE_ABOVE else "disagree")


def build_report(master, candidates, today, coverage=None, page_lookup=None):
    """page_lookup(url) -> {'published', 'modified', 'error'}; opens the page by default."""
    ours = our_prices(master, coverage or {})
    blocked = load_blocked_sites()
    levels = _promote.load_source_levels()
    withdrawn = _promote.load_withdrawn()
    page_lookup = page_lookup or fetch_page_dates
    report = {}
    for c in COMMODITIES:
        mine = ours.get(c)
        pool = []
        n_withdrawn = 0
        for cand in candidates:
            if cand["commodity"] != c:
                continue
            # matched on the price as found, before any state-to-national conversion
            if not cand.get("is_afex") and _promote.withdrawn_match(cand, withdrawn):
                n_withdrawn += 1
                continue
            cand = _promote.with_source_level(cand, levels)
            if cand.get("is_afex") and mine and mine["source"] == "AFEX":
                continue    # our price IS the AFEX price - nothing to compare
            if not cand.get("is_afex") and source_site(cand.get("source_url")) in READ_DIRECTLY:
                continue    # a web-search copy of a site the AFEX reader covers (afex_candidates)
            ok, sd = usable(cand, today)
            if ok and source_site(cand.get("source_url")) not in blocked:
                # A misdated web price (a 2023 wheat article read as Oct 2026) opened alert #6.
                # AFEX dates come from fetch_afex_prices.py, not the model.
                if not cand.get("is_afex"):
                    ok, _ = confirm_source_date(sd, page_lookup(cand["source_url"]))
                if ok:
                    # Like with like: a state's price is compared as its national
                    # equivalent (measured state gap), or not at all - a Lagos
                    # 50kg-bag price opened alert #7 against AFEX's national
                    # maize price (Nov 2026). pipeline/locations.py
                    nat = cand if cand.get("is_afex") else _promote.as_national(cand)
                    older = bool(mine) and (mine["date"] - sd).days > OLDER_THAN_OURS_DAYS
                    pool.append({**(nat or cand), "_sd": sd, "_one_state": nat is None, "_older": older})
        level = lambda x: str(x.get("price_level") or "").strip().lower()
        # A web price weeks older than our own latest real price can't show ours is wrong:
        # a 21 Nov Markarfi sorghum quote opened issue #22 against AFEX's 21 Dec price.
        comparable = lambda p: level(p) in COMPARE_LEVELS and not p["_one_state"] and not p["_older"]
        compared_all = latest_per_site([p for p in pool if comparable(p)])
        compared = drop_reprints(compared_all)      # one report on two websites counts once
        n_reprints = len(compared_all) - len(compared)
        compared_sites = {source_site(p["source_url"]) for p in compared_all}
        context = [p for p in drop_reprints(compared + latest_per_site(
                       [p for p in pool if not comparable(p)
                        and source_site(p["source_url"]) not in compared_sites]))
                   if not any(p is q for q in compared)]

        def show(p):
            out = {"price": round(p["price"]), "site": source_site(p["source_url"]), "url": p["source_url"],
                   "source_date": str(p["_sd"]), "level": level(p) or "not recorded",
                   "location": p.get("market_location"), "confidence": p.get("confidence")}
            if p.get("conversion"):     # price above is the national equivalent
                out.update(price_as_found=round(p["price_as_found"]), conversion=p["conversion"])
            if p["_one_state"]:
                out["not_compared"] = "one state's price, no measured gap to the national price"
            elif p.get("_older"):
                out["not_compared"] = (f"dated more than {OLDER_THAN_OURS_DAYS} days before our latest "
                                       "real price")
            return out

        entry = {"our_price": round(mine["price"]) if mine else None,
                 "our_date": str(mine["date"]) if mine else None,
                 "our_source": mine["source"] if mine else None,
                 "our_level": mine["level"] if mine else None,
                 "our_coverage": mine["coverage"] if mine else None,
                 "web_prices": [show(p) for p in sorted(compared, key=lambda p: p["price"])],
                 "other_web_prices": [show(p) for p in sorted(context, key=lambda p: p["price"])]}
        stale = mine is not None and (today - mine["date"]).days > MAX_SOURCE_AGE_DAYS
        if not mine:
            entry.update(status="no partner price", web_median=None, gap_pct=None)
        elif stale:
            entry.update(status="our price is old", web_median=(round(median(p["price"] for p in compared))
                                                              if compared else None), gap_pct=None)
        elif not compared:
            entry.update(status="no web price", web_median=None, gap_pct=None)
        else:
            # The exchange price leads when we have one: averaging it with a
            # single web article let one Lagos quote (800K) turn an AFEX
            # agreement (-10%) into a "disagree" for white maize (16 Oct 2026).
            afex = [p for p in compared if p.get("is_afex")]
            ref = afex if afex else compared
            med = median(p["price"] for p in ref)
            gap = med / mine["price"] - 1
            entry.update(status=status_for(gap), web_median=round(med), gap_pct=round(gap * 100, 1),
                         compared_with="AFEX exchange" if afex else f"web prices from {len(ref)} site(s)")
        notes = []
        if mine and mine["level"] == "retail":
            notes.append("Our price is a shop (retail) price: WFP publishes no wholesale price for this. "
                         "Wholesale should normally be below it.")
        if stale:
            notes.append(f"Our latest real price is {(today - mine['date']).days} days old - "
                         f"nothing current to compare against.")
        if mine and mine["source"] == "Web_search":
            notes.append("Our latest price itself came from the web, so this compares web sources with each other.")
        notes += sorted({p["note"] for p in compared + context if p.get("note")})
        others = sum(1 for p in compared if not p.get("is_afex"))
        if mine and others and any(p.get("is_afex") for p in compared):
            notes.append(f"Status uses the AFEX price; {others} other web price(s) listed for reference.")
        afex_days = max((p.get("afex_days") or 0 for p in compared + context if p.get("is_afex")), default=0)
        if afex_days > 1:
            notes.append(f"The AFEX price is the middle of its last {afex_days} trading days, "
                         "so one day's swing doesn't decide the status.")
        one_state = sum(1 for p in context if p["_one_state"])
        if one_state:
            notes.append(f"{one_state} web price(s) from one state's markets, with no measured gap to the "
                         "national price, are listed but not compared.")
        if any(p.get("conversion") for p in compared):
            notes.append("State prices are compared as national prices, converted with that state's "
                         "measured price gap.")
        if entry["web_prices"] and len(entry["web_prices"]) == 1:
            notes.append("Only one website - treat the comparison as a hint, not proof.")
        n_older = sum(1 for p in context if p.get("_older") and not p["_one_state"])
        if n_older:
            notes.append(f"{n_older} web price(s) dated more than {OLDER_THAN_OURS_DAYS} days before our "
                         "latest real price are listed but not compared.")
        if n_reprints:
            notes.append(f"{n_reprints} web price(s) left out as reprints of the same report on another "
                         "website (same article or same price and date) - counted once.")
        if n_withdrawn:
            notes.append(f"{n_withdrawn} web price(s) withdrawn after review are left out "
                         "(web_prices_withdrawn.csv).")
        entry["notes"] = notes
        report[c] = entry
    counts = {}
    for e in report.values():
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    return {"run_date": str(today), "basis": BASIS,
            "thresholds": {"check_above_pct": CHECK_ABOVE * 100, "disagree_above_pct": DISAGREE_ABOVE * 100,
                           "web_lookback_days": LOOKBACK_DAYS, "max_source_age_days": MAX_SOURCE_AGE_DAYS},
            "summary": counts, "commodities": report}


def fetch_candidates(conn, since):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT c.name, w.query_date, w.price_ngn_mt, w.source_url, w.source_date,
                   w.model_confidence, w.price_level, w.market_location
            FROM web_price_estimates w
            JOIN commodities c ON c.commodity_id = w.commodity_id
            WHERE w.query_date >= %s AND w.price_ngn_mt IS NOT NULL
        """, (since,))
        rows = cur.fetchall()
    return [{"commodity": r[0], "query_date": r[1], "price": float(r[2]), "source_url": r[3],
             "source_date": r[4], "confidence": r[5], "price_level": r[6], "market_location": r[7]}
            for r in rows]


def log_report(rep):
    logger.info(f"  Basis: {rep['basis']}")
    order = {"disagree": 0, "check": 1, "agree": 2, "our price is old": 3, "no web price": 4, "no partner price": 5}
    for c, e in sorted(rep["commodities"].items(), key=lambda kv: (order.get(kv[1]["status"], 9), kv[0])):
        if e["gap_pct"] is None:
            logger.info(f"    {e['status']:<16} {c:<16} ours {e['our_price'] or 0:>12,} ({e['our_source']}, {e['our_level']})")
        else:
            logger.info(f"    {e['status']:<16} {c:<16} ours {e['our_price']:>12,} ({e['our_source']}, {e['our_level']}) "
                        f"| web {e['web_median']:>12,} from {len(e['web_prices'])} site(s) | {e['gap_pct']:+.0f}%")
    logger.info(f"  Summary: {rep['summary']}")


def run_cross_check():
    logger.info("=" * 60)
    logger.info("STEP 16 - PRICE CROSS-CHECK (our price vs independent web prices)")
    logger.info("=" * 60)
    today = datetime.now(timezone.utc).date()

    candidates = afex_candidates()
    logger.info(f"  AFEX exchange prices: {len(candidates)} comparison(s)")
    db_url = os.environ.get("TSDB_URL")
    if not db_url and not os.environ.get("PGHOST"):
        logger.warning("  TSDB_URL/PGHOST not set - web search prices skipped, AFEX only")
    else:
        try:
            import psycopg2
            conn = psycopg2.connect() if os.environ.get("PGHOST") else psycopg2.connect(db_url)
            try:
                with conn.cursor() as cur:
                    ensure_web_estimates_schema(cur)
                conn.commit()
                candidates += fetch_candidates(conn, today - timedelta(days=LOOKBACK_DAYS))
            finally:
                conn.close()
        except Exception as e:
            logger.warning(f"  Could not read web search prices - AFEX only this run: {e}")

    master = pd.read_csv(PATHS["master"], parse_dates=["date"])
    rep = build_report(master, candidates, today, wfp_coverage())
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(rep, f, indent=2, default=str)
    log_report(rep)
    return True


if __name__ == "__main__":
    run_cross_check()
    sys.exit(0)
