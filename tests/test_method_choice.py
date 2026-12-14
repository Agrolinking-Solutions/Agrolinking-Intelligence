"""
Published forecast method (12 Dec 2026 audit, F3; John chose "price holds").

Replayed fairly, the old method rules lost to holding the latest real price at
every horizon, so every commodity holds the price unless config MOVING_METHODS
names a method John approved. The old rules keep running as a "challenger"
in the weekly fair test, which flags a commodity where they win on later prices.
"""
import importlib.util
import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *path.split("/")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_published_line_unless_approved(monkeypatch):
    sel = load("pipeline/13_select_forecaster.py", "sel")
    assert sel.published_method("Beans (white)") == "trend+season"
    assert sel.published_method("Eggs") == "infl+season"
    monkeypatch.setattr(sel, "MOVING_METHODS", {"Beans (white)": "infl@0.5"})
    assert sel.published_method("Beans (white)") == "infl@0.5"
    assert sel.published_method("Sesame") == "trend+season"
    monkeypatch.setattr(sel, "MOVING_METHODS", {"Sesame": "magic"})
    with pytest.raises(ValueError):
        sel.published_method("Sesame")


def test_only_reviewed_methods_are_switched_on():
    from config.settings import MOVING_METHODS
    approved = {"Meat (beef)": "infl+season", "Meat (goat)": "infl+season", "Eggs": "infl+season",
                "Fish (dried)": "infl+season"}                  # shop prices: inflation + season, 14 Dec 2026
    assert MOVING_METHODS == approved, "a moving method is switched on only after John's review"


def rising_pairs(weekly_growth=0.01):
    """Prices rising 1% a week: full inflation drift is exact, price holds lags."""
    audit = load("scripts/research/forecast_audit.py", "audit")
    rows = []
    for t in pd.date_range("2014-06-02", "2016-12-26", freq="W-MON"):
        for h in audit.REPORT_HORIZONS:
            actual = 100.0 * (1 + weekly_growth) ** ((t - pd.Timestamp("2015-01-05")).days / 7)
            held = actual / (1 + weekly_growth) ** h
            row = {"commodity": "X", "target": t, "h": h, "origin": t - pd.Timedelta(weeks=h), "actual": actual,
                   "naive_leaky": held, "start_was_filled": False, "real_age_weeks": 0.0}
            row.update({f"p_{m}": held for m in audit.CANDIDATES + audit.SHAPE_METHODS})
            row["p_infl@1.0"] = actual
            rows.append(row)
    return audit, pd.DataFrame(rows)


def test_fair_test_scores_what_is_published_and_flags_a_better_challenger():
    audit, pairs = rising_pairs()
    d = audit.nested(pairs, audit.PUBLISHED)
    assert set(d["method"]) == {"trend+season"}         # config PUBLISHED_METHOD
    assert (d["pred"] == d["p_trend+season"]).all()
    ch = audit.challenger(pairs, d)
    assert ch["ahead"] is True and ch["4w"] > ch["published_4w"] + 0.5
    assert "infl@1.0" in ch["methods_used"]


def test_no_flag_when_the_challenger_does_not_win():
    audit, pairs = rising_pairs(weekly_growth=0.0)     # flat prices: every method = price holds
    d = audit.nested(pairs, audit.PUBLISHED)
    assert audit.challenger(pairs, d)["ahead"] is False


def test_run_note_lists_a_flagged_challenger(tmp_path):
    st = load("pipeline/data_status.py", "st")
    p = tmp_path / "forecast_audit.json"
    p.write_text(json.dumps({"updated": "2026-12-14", "summary": {"challenger_ahead": ["Eggs"]},
                             "commodities": {"Eggs": {"challenger": {"1w": 97.9, "published_1w": 97.2,
                                                                     "4w": 97.5, "published_4w": 96.8,
                                                                     "methods_used": {"infl@0.5": 20}}}}}))
    lines = "\n".join(st.challenger_lines(str(p)))
    assert "Eggs: last two years 1 week 97.9% vs 97.2%" in lines and "MOVING_METHODS" in lines
    p.write_text(json.dumps({"summary": {"challenger_ahead": []}}))
    assert st.challenger_lines(str(p)) == []
