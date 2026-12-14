"""
Forecast accuracy audit - every commodity, every horizon, honestly.

What the daily method selection (13_select_forecaster.py) reports is the
accuracy of the method that scored best over the last two years. This audit
checks how much of that holds up when tested the way the forecasts are
actually used:

  1. No leak from filled-in prices or late data. A past forecast starts from
     the latest REAL price that had reached the pipeline by then (config
     PUBLICATION_LAG_DAYS: WFP ~4 weeks late, FEWS NET ~6, Agricome ~2).
     Interpolated rows after it were drawn towards the NEXT real price, so
     they are dropped (and model rows), and the result is compared with the
     leaky start (filled-in, instant data) the selection step once used.
  2. What is published (from 14 Dec 2026): config PUBLISHED_METHOD (recent
     real-price trend + half the usual seasonal pattern), unless config
     MOVING_METHODS names another approved method - that is the headline
     score. (12-14 Dec: the latest real price held.) The old method rules are replayed beside it as "challenger" and
     flagged ("challenger_ahead") where they beat it on later prices.
     Challenger: at every forecast date the method is picked with
     the same rules as 13_select_forecaster (weighted error over 4/8/13/26
     weeks, MIN_GAIN, inflation tie-break, long-range method at 6 months)
     using only results known by then (targets on or before the forecast
     date, last 104 weeks; sloped near-tie), and - like the live step - on test forecasts made
     with real data at most GAP_WEEKS old when there are enough of them.
  3. Scored on real prices from 2016 at 1, 4, 8, 13 and 26 weeks: error,
     error of "price holds", bias (too high or too low), whether the shown
     80% range (drift_models.range_halfwidth, widened for old data)
     contained the real price, and error by year.

Writes outputs/backtest/forecast_audit.json (served in /accuracy as
"fair_test") and prints a scorecard. Run every Monday by the daily pipeline
(step 06c) with --rebuild --no-variants.
Run: python scripts/research/forecast_audit.py [--rebuild] [--no-variants | --variants=baseline,near-tie]
"""

import os, sys, json
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from config.settings import (PATHS, COMMODITIES, SCORED_SOURCES, MOVING_METHODS, CHALLENGER_MARGIN,
                             PUBLISHED_METHOD)
from pipeline.drift_models import CANDIDATES, SHAPE_METHODS, point_forecasts, range_halfwidth, arrival_dates, known_at, NOT_KNOWN_YET

FEATURES_DIR = os.path.join(os.path.dirname(PATHS["master"]), "features")
OUT = os.path.join(ROOT, "outputs", "backtest", "forecast_audit.json")
ROWS_OUT = os.path.join(ROOT, "outputs", "backtest", "forecast_audit_rows.csv")
RECENT_WEEKS = 104    # also score the last two years, the window the daily selection reports on
HORIZONS = (4, 8, 13, 26)
HORIZON_W = {4: 0.4, 8: 0.3, 13: 0.2, 26: 0.1}
REPORT_HORIZONS = (1,) + HORIZONS   # as 13_select_forecaster: 1 week is scored, not used to choose
WINDOW_WEEKS, MIN_TARGETS, MIN_GAIN = 104, 6, 0.3
TIE_METHOD, TIE_MARGIN, LONG_MIN_GAIN = "infl@0.5", 0.3, 1.0
SLOPE_MAX_6M_COST = 3.0   # same as 13_select_forecaster: sloped near-tie
SCORE_FROM = "2016-01-01"
BAND_K = 1.6          # the old fixed rule (half-width = 1.6 x mean abs error), kept as a variant
GAP_WEEKS = 12        # same as 13_select_forecaster: choose methods on normal-condition pairs
FRESH_WEEKS = 4       # same as 13_select_forecaster: "fresh data" is a latest real price at most this old
STALE_WEEKS = 12      # same as 13_select_forecaster: no real price this recent -> left out of the summary


def safe_name(c):
    return c.lower().replace(" ", "_").replace("(", "").replace(")", "")


def pairs_for(commodity):
    df = pd.read_csv(os.path.join(FEATURES_DIR, f"features_{safe_name(commodity)}.csv"), parse_dates=["date"])
    df = df.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
    df = df[[c for c in ("date", "price_ngn_mt", "data_source", "food_inflation_yoy") if c in df.columns]]
    # Scored only on completed prices, as 13_select_forecaster and the live
    # step are; a provisional WFP month may still be a forecast's start.
    real = df[df["data_source"].isin(SCORED_SOURCES)]
    df = df.assign(arrived=arrival_dates(df))
    rows = []
    for _, t in real[real["date"] >= pd.Timestamp(SCORE_FROM) - pd.Timedelta(weeks=WINDOW_WEEKS + 26)].iterrows():
        for h in REPORT_HORIZONS:
            o = t["date"] - pd.Timedelta(weeks=h)
            leaky = df[df["date"] <= o]
            if len(leaky) < 20:
                continue
            # what a forecast made then could use: real prices that had arrived,
            # no filled-in rows past the latest of them
            clean, last_real = known_at(df, o)
            if last_real is None or len(clean) < 20:
                continue
            p_clean = point_forecasts(clean, float(clean["price_ngn_mt"].iloc[-1]), clean["date"].iloc[-1], t["date"],
                                      commodity=commodity)
            leaky_start = float(leaky["price_ngn_mt"].iloc[-1])
            row = {"commodity": commodity, "target": t["date"], "h": h, "origin": o, "actual": float(t["price_ngn_mt"]),
                   "naive_leaky": leaky_start, "start_was_filled": bool(leaky["data_source"].iloc[-1] in NOT_KNOWN_YET),
                   "real_age_weeks": (o - last_real).days / 7}
            row.update({f"p_{m}": float(p_clean[m]) for m in CANDIDATES + SHAPE_METHODS})
            rows.append(row)
    return pd.DataFrame(rows)


BASELINE = {"min_gain": MIN_GAIN, "tie": True, "long": True, "band": ("calibrated", None), "gap": True, "tie_1m": True,
            "slope_tie": True}
# What is published (13_select_forecaster.published_method): config
# PUBLISHED_METHOD unless config MOVING_METHODS names another approved method.
# BASELINE (the old rules) is replayed next to it as the "challenger".
# A variant may set "default" / "overrides" to replay another published rule.
PUBLISHED = {**BASELINE, "published": True}


def published_for(commodity, cfg=PUBLISHED):
    return cfg.get("overrides", MOVING_METHODS).get(commodity, cfg.get("default", PUBLISHED_METHOD))


def errors_by_h(avail):
    """Mean % error by horizon of every method with forecasts in avail: {method: {h: error}}."""
    out = {}
    if avail.empty or (avail["h"] == 4).sum() < MIN_TARGETS:     # as choose(): too few to measure
        return out
    for m in CANDIDATES + SHAPE_METHODS:
        if f"p_{m}" in avail.columns and len(avail):
            ape = (avail[f"p_{m}"] - avail["actual"]).abs() / avail["actual"] * 100
            out[m] = ape.groupby(avail["h"]).mean().to_dict()
    return out


def guard_6m(best, long, by26):
    """The 6-month forecast is never worse than "price holds" by LONG_MIN_GAIN or more (by26: method -> 6-month error)."""
    if "naive" not in by26 or not np.isfinite(by26["naive"]):
        return best, long
    if long and by26.get(long, np.inf) - by26["naive"] >= LONG_MIN_GAIN:
        long = None
    if not long and best != "naive" and by26.get(best, np.inf) - by26["naive"] >= LONG_MIN_GAIN:
        best = "naive"
    return best, long


def choose(avail, cfg=BASELINE, full=None):
    """Same rules as 13_select_forecaster on the pairs known at the time. Returns (short, long, mape_by_h).
    full: every pair known at the time (gaps included), for the 6-month guard on the full record."""
    if avail.empty or (avail["h"] == 4).sum() < MIN_TARGETS:
        return "naive", None, {}
    ape = {m: (avail[f"p_{m}"] - avail["actual"]).abs() / avail["actual"] * 100 for m in CANDIDATES}
    by_h = {m: ape[m].groupby(avail["h"]).mean() for m in CANDIDATES}
    if not all(h in by_h["naive"].index for h in HORIZONS):
        return "naive", None, {m: by_h[m].to_dict() for m in CANDIDATES}
    score = {m: sum(HORIZON_W[h] * by_h[m].get(h, np.inf) for h in HORIZONS) for m in CANDIDATES}
    best = min(score, key=score.get)
    if cfg.get("tie_1m"):     # as 13_select_forecaster: near-tie -> the most accurate at 1 month
        close = [m for m in CANDIDATES if score[m] - score[best] < cfg["min_gain"]]
        best = min(close, key=lambda m: by_h[m].get(4, np.inf))
    if best != "naive" and score["naive"] - score[best] < cfg["min_gain"]:
        best = "naive"
    if cfg["tie"] and best == "naive" and score[TIE_METHOD] - score["naive"] <= TIE_MARGIN:
        best = TIE_METHOD
    same_as_naive = {m for m in CANDIDATES if m != "naive" and np.allclose(
        [by_h[m].get(h, np.nan) for h in HORIZONS], [by_h["naive"].get(h, np.nan) for h in HORIZONS], equal_nan=True)}
    if cfg.get("slope_tie") and best == "naive":     # as 13_select_forecaster.sloped_tie
        n = by_h["naive"]
        ok = [m for m in CANDIDATES if m != "naive" and m not in same_as_naive and np.isfinite(score[m])
              and by_h[m].get(1, np.inf) - n.get(1, np.nan) <= TIE_MARGIN
              and by_h[m].get(4, np.inf) - n.get(4, np.nan) <= TIE_MARGIN
              and by_h[m].get(26, np.inf) - n.get(26, np.nan) <= SLOPE_MAX_6M_COST]
        if ok:
            best = min(ok, key=score.get)
    long = None
    if not cfg["long"]:
        return best, None, {m: by_h[m].to_dict() for m in CANDIDATES}
    l26 = {m: by_h[m].get(26, np.inf) for m in CANDIDATES}
    others = {m: v for m, v in l26.items() if m not in {"naive", best} | same_as_naive}
    if others:
        cand = min(others, key=others.get)
        if l26[best] - others[cand] >= LONG_MIN_GAIN:
            long = cand
    if cfg.get("guard") == "choice":
        best, long = guard_6m(best, long, l26)
    elif cfg.get("guard") == "all" and full is not None:
        f26 = full[full["h"] == 26]
        if len(f26) >= MIN_TARGETS:
            best, long = guard_6m(best, long, {m: float(((f26[f"p_{m}"] - f26["actual"]).abs() / f26["actual"]).mean() * 100)
                                               for m in CANDIDATES})
    return best, long, {m: by_h[m].to_dict() for m in CANDIDATES}


def nested(pairs, cfg=BASELINE):
    pairs = pairs.sort_values("target").reset_index(drop=True)
    out = []
    by_origin = {}      # everything below depends only on the forecast date
    for i, r in pairs.iterrows():
        if r["target"] < pd.Timestamp(SCORE_FROM):
            continue
        if r["origin"] not in by_origin:
            avail = pairs[(pairs["target"] <= r["origin"]) & (pairs["target"] > r["origin"] - pd.Timedelta(weeks=WINDOW_WEEKS))]
            if cfg.get("published"):
                short, long = published_for(r["commodity"], cfg), None
            else:
                normal = avail[avail["real_age_weeks"] <= GAP_WEEKS]
                use_normal = (cfg.get("gap") and (normal["h"] == 4).sum() >= MIN_TARGETS
                              and all(h in set(normal["h"]) for h in HORIZONS))
                short, long, _ = choose(normal if use_normal else avail, cfg, full=avail)
            mape = errors_by_h(avail)     # ranges use the error on all pairs, as the live step reports
            by_origin[r["origin"]] = (avail, short, long, mape, avail[avail["real_age_weeks"] <= FRESH_WEEKS])
        avail, short, long, mape, fresh_av = by_origin[r["origin"]]
        method = long if (long and r["h"] == 26) else short
        pred = r[f"p_{method}"]
        kind, k = cfg["band"]
        m_err = mape.get(method, {}).get(r["h"]) if mape else None
        m_err = m_err if m_err is not None and m_err == m_err else 10.0
        f = fresh_av[fresh_av["h"] == r["h"]]
        f_err = (float(((f[f"p_{method}"] - f["actual"]).abs() / f["actual"]).mean() * 100)
                 if len(f) >= MIN_TARGETS else None)
        if kind == "calibrated":     # as 05_forecast: fresh-data error when today's data is fresh
            base = f_err if (r["real_age_weeks"] <= FRESH_WEEKS and f_err is not None) else m_err
            hw = float(range_halfwidth(base, r["h"], max(r["real_age_weeks"], 0.0)))
        elif kind == "mae":
            m_err = mape.get(method, {}).get(r["h"]) if mape else None
            hw = min(max(m_err if m_err == m_err and m_err is not None else 10.0, 2.0) / 100 * k, 0.6)
        else:   # quantile of past absolute errors of this method at this horizon
            past = avail[avail["h"] == r["h"]]
            errs = ((past[f"p_{method}"] - past["actual"]).abs() / past["actual"]).values
            hw = float(np.quantile(errs, k / 100)) if len(errs) >= MIN_TARGETS else 0.15
            hw = min(max(hw, 0.02), 0.8)
        out.append({**r.to_dict(), "method": method, "pred": pred, "lo": pred * (1 - hw), "hi": pred * (1 + hw),
                    "err_all": m_err, "err_fresh": f_err})
    return pd.DataFrame(out)


def score(d):
    e = (d["pred"] - d["actual"]) / d["actual"] * 100
    naive = (d["p_naive"] - d["actual"]).abs() / d["actual"] * 100
    leaky = (d["naive_leaky"] - d["actual"]).abs() / d["actual"] * 100
    years = d.assign(ae=e.abs()).groupby(d["target"].dt.year)["ae"].mean().round(1)
    return {"n": int(len(d)), "accuracy_pct": round(100 - e.abs().mean(), 1),
            "naive_accuracy_pct": round(100 - naive.mean(), 1),
            "naive_with_filled_start_accuracy_pct": round(100 - leaky.mean(), 1),
            "share_started_from_filled_price_pct": round(d["start_was_filled"].mean() * 100, 1),
            "bias_pct": round(e.mean(), 1),
            "range_coverage_pct": round(((d["actual"] >= d["lo"]) & (d["actual"] <= d["hi"])).mean() * 100, 1),
            "error_by_year_pct": {int(k): float(v) for k, v in years.items()},
            "methods_used": d["method"].value_counts().to_dict()}


def challenger(pairs, published):
    """
    The old method rules (BASELINE) replayed on the same history, scored on
    the last two years like the published forecast. ahead = they beat what
    is published by CHALLENGER_MARGIN points at 1 week AND 1 month: a case
    for John to review before the method goes into config MOVING_METHODS.
    """
    d = nested(pairs, BASELINE)
    if d.empty:
        return None
    acc = lambda x: round(100 - float(((x["pred"] - x["actual"]).abs() / x["actual"]).mean() * 100), 1) if len(x) else None
    out = {"rules": "pre-Dec 2026 method choice (13_select_forecaster.choose)"}
    # the whole record from SCORE_FROM too: 2016-24's steady inflation favoured
    # a drift for meat and eggs, the last two years did not (Dec 2026)
    for h in (1, 4):
        out[f"all_years_{h}w"] = acc(d[d["h"] == h])
        out[f"all_years_published_{h}w"] = acc(published[published["h"] == h])
    end = d["target"].max() - pd.Timedelta(weeks=RECENT_WEEKS)
    d, pub = d[d["target"] > end], published[published["target"] > end]
    out["methods_used"] = d[d["h"] == 4]["method"].value_counts().to_dict()
    for h in REPORT_HORIZONS:
        out[f"{h}w"] = acc(d[d["h"] == h])
        out[f"published_{h}w"] = acc(pub[pub["h"] == h])
    out["ahead"] = bool(all(out[f"{h}w"] is not None and out[f"published_{h}w"] is not None
                            and out[f"{h}w"] - out[f"published_{h}w"] >= CHALLENGER_MARGIN for h in (1, 4)))
    return out


def verdict(s4, s26, reported, s1=None):
    issues = []
    if s4["accuracy_pct"] < s4["naive_accuracy_pct"] - 0.3:
        issues.append(f"1-month forecast worse than 'price holds' ({s4['accuracy_pct']}% vs {s4['naive_accuracy_pct']}%)")
    if s4["accuracy_pct"] < 90:
        issues.append(f"1-month accuracy below 90% ({s4['accuracy_pct']}%)")
    if abs(s4["bias_pct"]) > 3:
        issues.append(f"1-month forecasts {'too high' if s4['bias_pct'] > 0 else 'too low'} by {abs(s4['bias_pct'])}% on average")
    for s, lab in ((s1, "1-week"), (s4, "1-month"), (s26, "6-month")):
        if s and not (70 <= s["range_coverage_pct"] <= 90):
            issues.append(f"{lab} range holds the real price {s['range_coverage_pct']}% of the time (aim 80%)")
    yrs = s4["error_by_year_pct"]
    if len(yrs) >= 3:
        worst = max(yrs, key=yrs.get)
        if yrs[worst] > 2 * (100 - s4["accuracy_pct"]) and yrs[worst] > 10:
            issues.append(f"{worst} much worse than other years ({yrs[worst]}% error)")
    if reported is not None and reported - s4["accuracy_pct"] > 2:
        issues.append(f"reported {reported}% vs {s4['accuracy_pct']}% when tested fairly")
    return ("passes" if not issues else "needs attention"), issues


if __name__ == "__main__":
    sel = json.load(open(os.path.join(ROOT, "outputs", "backtest", "model_selection.json")))
    report = {"updated": pd.Timestamp.today().date().isoformat(), "scored_from": SCORE_FROM, "commodities": {}}
    all_rows = []
    PAIRS_CACHE = os.path.join(ROOT, "outputs", "backtest", "audit_pairs.csv")
    if os.path.exists(PAIRS_CACHE) and "--rebuild" not in sys.argv:
        cached = pd.read_csv(PAIRS_CACHE, parse_dates=["target", "origin"])
    else:
        built = []
        for c in COMMODITIES:
            if c == "Rice":
                continue
            try:
                built.append(pairs_for(c))
            except FileNotFoundError:
                continue
        cached = pd.concat(built, ignore_index=True)
        cached.to_csv(PAIRS_CACHE, index=False)
    by_c = {c: g for c, g in cached.groupby("commodity")}
    for c in COMMODITIES:
        if c not in by_c:
            continue
        p = by_c[c]
        d = nested(p, PUBLISHED)
        all_rows.append(d)
        if d.empty or (d["h"] == 4).sum() < MIN_TARGETS:
            report["commodities"][c] = {"verdict": "not enough real prices to test", "n_4w": int((d["h"] == 4).sum()) if len(d) else 0}
            print(f"{c:15} not enough real prices to test")
            continue
        s = {f"{h}w": score(d[d["h"] == h]) for h in REPORT_HORIZONS if (d["h"] == h).sum() >= MIN_TARGETS}
        rep = (sel.get(c) or {}).get("accuracy_4w")
        recent = d[d["target"] > d["target"].max() - pd.Timedelta(weeks=RECENT_WEEKS)]
        s_recent = {f"{h}w": score(recent[recent["h"] == h]) for h in REPORT_HORIZONS if (recent["h"] == h).sum() >= MIN_TARGETS}
        v, issues = verdict(s["4w"], s.get("26w"), rep, s.get("1w"))
        last_real = p["target"].max()
        stale = (pd.Timestamp.today().normalize() - last_real).days > STALE_WEEKS * 7
        report["commodities"][c] = {"verdict": v, "issues": issues, "reported_accuracy_4w": rep, "horizons": s,
                                    "last_two_years": s_recent, "last_real_price": f"{last_real:%Y-%m-%d}",
                                    "in_summary": not stale, "challenger": challenger(p, d)}
        a1, a4, a26 = s.get("1w", {}), s["4w"], s.get("26w", {})
        print(f"{c:15} {v:16} 1w {a1.get('accuracy_pct', float('nan')):5.1f}% (naive {a1.get('naive_accuracy_pct', float('nan')):5.1f}, "
              f"range {a1.get('range_coverage_pct', float('nan')):.0f}%) | 1m {a4['accuracy_pct']:5.1f}% (naive {a4['naive_accuracy_pct']:5.1f}, filled-start {a4['naive_with_filled_start_accuracy_pct']:5.1f}, "
              f"bias {a4['bias_pct']:+.1f}, range {a4['range_coverage_pct']:.0f}%) | 6m {a26.get('accuracy_pct', float('nan')):5.1f}% "
              f"range {a26.get('range_coverage_pct', float('nan')):.0f}% | reported {rep} | n={a4['n']}")
    # The summary covers the same commodities as the daily headline
    # (13_select_forecaster): a past record says nothing about a forecast
    # that today starts from a months-old price (Wheat, Yellow maize).
    counted = {c: v for c, v in report["commodities"].items() if "horizons" in v and v["in_summary"]}
    acc = [v["horizons"]["4w"]["accuracy_pct"] for v in counted.values()]
    acc1 = [v["horizons"]["1w"]["accuracy_pct"] for v in counted.values() if "1w" in v["horizons"]]
    report["summary"] = {"mean_1_month_accuracy_pct": round(float(np.mean(acc)), 1),
                         "commodities_at_95": int(sum(a >= 95 for a in acc)), "commodities_tested": len(acc),
                         "mean_1_week_accuracy_pct": round(float(np.mean(acc1)), 1) if acc1 else None,
                         "commodities_at_95_1_week": int(sum(a >= 95 for a in acc1)),
                         "passes": sum(v.get("verdict") == "passes" for v in counted.values()),
                         "published": f"{PUBLISHED_METHOD}, except " + (", ".join(f"{k}: {m}" for k, m in MOVING_METHODS.items()) or "none"),
                         "challenger_ahead": sorted(c for c, v in counted.items() if (v.get("challenger") or {}).get("ahead")),
                         "left_out_no_recent_real_price": sorted(c for c, v in report["commodities"].items()
                                                                 if "horizons" in v and not v["in_summary"])}
    print("SUMMARY", report["summary"])
    with open(OUT, "w") as f:
        json.dump(report, f, indent=2, default=str)
    pd.concat(all_rows).to_csv(ROWS_OUT, index=False)

    if "--no-variants" in sys.argv:
        sys.exit(0)

    # Variants: the same history with one rule changed at a time
    variants = {
        "published (config PUBLISHED_METHOD / MOVING_METHODS)": PUBLISHED,
        "price holds for all (12-14 Dec 2026)": {**PUBLISHED, "default": "naive", "overrides": {}},
        "old rules (challenger)": BASELINE,
        "old ranges (fixed 1.6 x error)": {**BASELINE, "band": ("mae", BAND_K)},
        "choose methods on all pairs (gaps included)": {**BASELINE, "gap": False},
        "ranges: 80th percentile of past errors": {**BASELINE, "band": ("q", 80)},
        "ranges: 85th percentile of past errors": {**BASELINE, "band": ("q", 85)},
        "leave 'price holds' only for a 1-point gain": {**BASELINE, "min_gain": 1.0},
        "no inflation tie-break": {**BASELINE, "tie": False},
        "no sloped near-tie (flat 'price holds' kept)": {**BASELINE, "slope_tie": False},
        "no long-range blend": {**BASELINE, "long": False},
        "near-tie by weighted score only (no 1-month preference)": {**BASELINE, "tie_1m": False},
        # 10 Nov 2026: neither guard helps (1m 89.09 -> 89.03 / 89.02, 6m 74.89 -> 74.88 / 74.71);
        # not adopted. Cocoa's 6-month gap to "price holds" was mostly the trend
        # reading estimate rows (drift_models.TREND_SOURCES).
        "6-month guard on the pairs the method is chosen on": {**BASELINE, "guard": "choice"},
        "6-month guard on all pairs (gaps included)": {**BASELINE, "guard": "all"},
    }
    only = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--variants=")), None)
    if only:      # e.g. --variants=baseline,near-tie
        variants = {k: v for k, v in variants.items() if any(k.startswith(o) for o in only.split(","))}
    print("\nVARIANTS (mean over commodities; last two years in brackets)")
    report["variants"] = {}
    for name, cfg in variants.items():
        accs, biases, cov4, cov26, acc26, n95, r_accs = [], [], [], [], [], 0, []
        for c, p in by_c.items():
            d = nested(p, cfg)
            if d.empty or (d["h"] == 4).sum() < MIN_TARGETS:
                continue
            s4 = score(d[d["h"] == 4])
            accs.append(s4["accuracy_pct"]); biases.append(abs(s4["bias_pct"])); cov4.append(s4["range_coverage_pct"])
            n95 += s4["accuracy_pct"] >= 95
            rec = d[(d["h"] == 4) & (d["target"] > d["target"].max() - pd.Timedelta(weeks=RECENT_WEEKS))]
            if len(rec) >= MIN_TARGETS:
                r_accs.append(score(rec)["accuracy_pct"])
            if (d["h"] == 26).sum() >= MIN_TARGETS:
                s26 = score(d[d["h"] == 26]); acc26.append(s26["accuracy_pct"]); cov26.append(s26["range_coverage_pct"])
        row = {"accuracy_1m": round(np.mean(accs), 2), "accuracy_1m_last_2y": round(np.mean(r_accs), 2),
               "accuracy_6m": round(np.mean(acc26), 2), "abs_bias_1m": round(np.mean(biases), 2),
               "range_coverage_1m": round(np.mean(cov4), 1), "range_coverage_6m": round(np.mean(cov26), 1),
               "commodities_at_95": int(n95)}
        report["variants"][name] = row
        print(f"  {name:<46} 1m {row['accuracy_1m']:.2f}% ({row['accuracy_1m_last_2y']:.2f}%) | 6m {row['accuracy_6m']:.2f}% | "
              f"|bias| {row['abs_bias_1m']:.2f} | ranges hold {row['range_coverage_1m']:.0f}% / {row['range_coverage_6m']:.0f}% | 95%+: {row['commodities_at_95']}")
    with open(OUT, "w") as f:
        json.dump(report, f, indent=2, default=str)
    print("->", OUT)
