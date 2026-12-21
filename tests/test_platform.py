"""
Platform honesty fixes from the 12 Dec 2026 audit (Phase 1): what the site and
API say, not the forecast numbers. Each test names the audit finding it guards.
"""
import importlib.util
import json
import os
import sys
from datetime import datetime

import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(step):
    spec = importlib.util.spec_from_file_location(step, os.path.join(ROOT, "pipeline", f"{step}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def master_rows(rows):
    """rows: (commodity, date, price, data_source)"""
    return pd.DataFrame([{"commodity": c, "date": pd.Timestamp(d), "price_ngn_mt": p, "data_source": s,
                          "record_type": "forecast" if s == "Agrolinking_validated" else "historical"}
                         for c, d, p, s in rows])


# ── P5: flat is flat ────────────────────────────────────────────────────────

def test_flat_prices_are_flat_not_down():
    v, i = load("06_validate"), load("08_intelligence")
    for f in (v.direction_of, i.direction_of):
        assert f(0.0) == "flat" and f(-0.08) == "flat" and f(0.49) == "flat"
        assert f(0.5) == "up" and f(-0.5) == "down" and f(None) == ""
    import api
    assert "stay about the same" in api.outlook_sentence(0.0)
    assert "fall by 2.0%" in api.outlook_sentence(-2.0)


# ── P6: a price checked against itself is not "validated" ───────────────────

def test_forecast_built_from_the_reference_is_unchecked(monkeypatch):
    v = load("06_validate")
    monkeypatch.setattr(v, "get_reference_price", lambda c: (974_930.0, "WFP_provisional real price (2026-11-09)"))
    vals = [974_930.0, 980_000.0]
    fc = {"last_known_price": 974_930.0, "last_known_date": "2026-11-09", "last_real_price": 974_930.0,
          "horizons": {h: {"ensemble": {"values": vals, "lower_ci": vals, "upper_ci": vals,
                                        "models_used": ["champion:naive"]},
                           "forecast_end": "2026-12-01"} for h in ("daily", "monthly")}}
    out = v.validate_commodity("Beans (white)", fc)["validation"]
    assert out["status"] == "unchecked" and out["within_target"] is None
    assert out["start_price"] == 974_930.0 and "reference_price" not in out
    assert "No newer real price" in out["note"]
    assert v.check_note(out).startswith("unchecked: built from the latest real price")

    # a NEWER real price than the start is a real check
    monkeypatch.setattr(v, "get_reference_price", lambda c: (1_100_000.0, "WFP real price (2026-12-07)"))
    out = v.validate_commodity("Beans (white)", fc)["validation"]
    assert out["status"] == "validated" and out["within_target"] is False     # 11.4% apart
    assert out["reference_price"] == 1_100_000.0


# ── P1 / P7: shortage-surplus and early warning on real prices ──────────────

def white_maize_master():
    # the real series in the master on 12 Dec 2026 (FEWS NET, then AFEX)
    weeks = pd.date_range("2026-09-07", "2026-12-07", freq="W-MON")
    real = [("Maize (white)", d, p, "FEWS_NET" if d < pd.Timestamp("2026-11-02") else "AFEX")
            for d, p in zip(weeks, [372_750, 378_750, 378_250, 388_750, 397_750, 402_650, 415_500,
                                    418_750, 416_520, 428_670, 463_620, 482_460, 484_460, 527_810])]
    # our own rows must not count: a forecast far above, a self-estimate near today
    ours = [("Maize (white)", "2026-12-14", 900_000.0, "Agrolinking_validated"),
            ("Maize (white)", "2026-11-23", 520_000.0, "Interpolated"),
            ("Sesame", "2026-12-07", 1_500_000.0, "Agricome"),
            ("Wheat", "2026-04-13", 700_000.0, "Agrolinking_primary")]
    return master_rows(real + ours)


def test_shortage_surplus_is_centred_and_uses_real_prices():
    i = load("08_intelligence")
    run = datetime(2026, 12, 12)
    scores, not_scored = i.compute_shortage_surplus_scores({}, {}, run, master=white_maize_master())
    wm = scores["Maize (white)"]
    # +23% on its 3-month real average and +23% in 4 weeks: tight, not "Surplus"
    assert wm["label"] == "Shortage" and wm["price_signal"] < 10 and wm["trend_signal"] == 0
    assert 20 < wm["pct_vs_avg_3m"] < 25
    assert wm["latest_real_date"] == "2026-12-07"
    # one price, no history: at its own average -> price signal 50, no trend -> 50
    assert scores["Sesame"]["price_signal"] == 50 and scores["Sesame"]["trend_signal"] == 50
    assert "Wheat" in not_scored and "days old" in not_scored["Wheat"]
    assert "Maize (yellow)" in not_scored


def test_season_signal_reads_the_crop_calendar():
    i = load("08_intelligence")
    assert i.season_signal("Sesame", 12)[0] == 80           # harvest Oct-Dec
    assert i.season_signal("Maize (white)", 7)[0] == 20     # lean months before the harvest
    assert i.season_signal("Meat (beef)", 7)[0] == 50       # no crop season


def test_early_warning_uses_real_prices_only():
    i = load("08_intelligence")
    run = datetime(2026, 12, 12)
    alerts, summary, not_assessed = i.compute_alert_status({}, {}, run, master=white_maize_master())
    wm = alerts["Maize (white)"]
    assert wm["current_price"] == 527_810 and wm["current_price_source"] == "AFEX"
    assert wm["alert_level"] == "High" and 20 < wm["pct_vs_avg_3m"] < 25
    assert "Wheat" in not_assessed and "Sesame" in not_assessed      # 1 real price in 3 months
    assert summary["high"] == 1 and summary["not_assessed"] == len(not_assessed)
    assert "ALPS method" not in wm["threshold_used"]


def test_volatility_ignores_our_own_rows():
    i = load("08_intelligence")
    m = master_rows([("Eggs", d, 6_400.0 + k, "Agrolinking_validated")
                     for k, d in enumerate(pd.date_range("2026-11-16", "2026-12-11", freq="D"))]
                    + [("Eggs", "2026-11-09", 6_396.0, "WFP_provisional")])
    _, _, per = i.compute_volatility(datetime(2026, 12, 12), master=m)
    assert per["Eggs"] is None, "the forecast curve's smoothness is not market volatility"


# ── P2 / P8: arbitrage and spreads ──────────────────────────────────────────

def zonal(prices):
    """prices: {state: (price, factor_source)} for Maize (white) and Eggs"""
    from pipeline.routes_table import STATES
    zones = {}
    for st, (p, src) in prices.items():
        z = zones.setdefault(STATES[st]["zone"], {"states": {}})
        z["states"][st] = {"Maize (white)": {"state_price": p, "factor_source": src},
                           "Eggs": {"state_price": p / 100, "factor_source": src}}
    return {"zones": zones}


def test_arbitrage_uses_road_distance_and_measured_gaps_only():
    i = load("08_intelligence")
    z = zonal({"Kogi": (400_000.0, "measured_fews_2023_2026"), "Borno": (600_000.0, "measured_wfp_2019_2023"),
               "Lagos": (900_000.0, "estimated")})
    arb, not_computed = i.compute_arbitrage(z, {})
    a = arb["Maize (white)"]
    assert (a["source_state"], a["destination_state"]) == ("Kogi", "Borno"), "Lagos is a guessed gap"
    assert a["distance_km"] == 989, "was 100: the difference of two distances from Kano"
    assert a["freight_cost_ngn_kg"] == pytest.approx(118.68)
    assert "Eggs" in not_computed and "Eggs" not in arb
    only_guesses = i.compute_arbitrage(zonal({"Kogi": (1.0, "estimated"), "Borno": (2.0, "estimated")}), {})
    assert only_guesses[0] == {} and "need 2" in only_guesses[1]["Maize (white)"]


def test_spreads_say_which_prices_are_guesses():
    i = load("08_intelligence")
    sp = i.compute_state_spread(zonal({"Kogi": (400_000.0, "measured_fews_2023_2026"),
                                       "Borno": (500_000.0, "measured_wfp_2019_2023"),
                                       "Lagos": (900_000.0, "estimated")}))["Maize (white)"]
    assert sp["high_state"] == "Lagos" and sp["high_is_estimate"] and not sp["low_is_estimate"]
    assert sp["states_estimated"] == 1 and sp["measured_spread_pct"] == 25.0


def test_routes_and_arbitrage_share_one_distance_table():
    from pipeline.routes_table import road_distance
    import api
    from pipeline.routes_table import STATES, DISTANCES
    assert road_distance("Kogi", "Borno") == (989, "direct")
    assert road_distance("Oyo", "Lagos") == (133, "direct")
    assert road_distance("Lagos", "Lagos") == (None, None)
    r = next(x for x in api.route_distances()["routes"] if {x["origin"], x["destination"]} == {"Kogi", "Borno"})
    assert r["distance_km"] == 989


def test_every_state_pair_has_a_real_distance():
    # 21 Dec 2026: unlisted pairs went through Kano (Kaduna-Oyo 1,055 km, real 647)
    from pipeline.routes_table import STATES, DISTANCES, road_distance
    names = list(STATES)
    pairs = [(a, b) for i, a in enumerate(names) for b in names[i + 1:]]
    assert len(DISTANCES) == len(pairs) == 66
    assert all(road_distance(a, b)[1] == "direct" for a, b in pairs)
    assert road_distance("Kaduna", "Oyo") == (647, "direct")
    assert road_distance("Anambra", "Delta") == (13, "direct")


# ── P4: an estimate's correction is not a market move ───────────────────────

def test_yellow_maize_change_follows_white_maize_corrections():
    z = load("07_zonal_forecast")
    est = {"start_is_estimate": True, "last_real_price": 220_420.0, "last_real_date": "2023-01-09",
           "start_from": {"price": 529_740.09, "date": "2026-12-07", "source": "Sibling_estimate"}}
    assert z.price_basis(est) == (529_740.09, "2026-12-07") and z.is_estimate_basis(est)
    real = {"2026-12-07": 527_810.0 * 1.023}                 # white maize's week was revised
    kind, _ = z.classify_change(z.price_basis(est), (539_949.63, "2026-12-07"), real)
    assert kind == z.CHANGE_REVISION
    plain = {"start_is_estimate": True, "last_real_price": 527_810.0, "last_real_date": "2026-12-07"}
    assert z.price_basis(plain) == (527_810.0, "2026-12-07") and not z.is_estimate_basis(plain)


# ── P11: what the food index basket holds ───────────────────────────────────

def test_food_index_flags_shop_prices_estimates_and_old_prices():
    i = load("08_intelligence")
    b = {c: {} for c in ("Eggs", "Maize (yellow)", "Wheat", "Sorghum")}
    validated = {"Eggs": {"last_real_date": "2026-11-09"},
                 "Maize (yellow)": {"start_from": {"price": 1}, "last_real_date": "2023-01-09"},
                 "Wheat": {"last_real_date": "2026-04-13"},
                 "Sorghum": {"last_real_date": "2026-11-30", "start_is_estimate": True}}
    note = i.label_fpi_breakdown(b, validated, datetime(2026, 12, 12))
    assert b["Eggs"]["price_type"] == "shop (retail)" and b["Sorghum"]["price_type"] == "wholesale"
    assert b["Maize (yellow)"]["is_estimate"] and not b["Sorghum"]["is_estimate"]
    assert b["Wheat"]["real_price_old"] and not b["Sorghum"]["real_price_old"]
    assert "Eggs" in note and "Maize (yellow)" in note and "Wheat" in note and "Sorghum" not in note


def test_fpi_history_starts_at_the_real_base(tmp_path, monkeypatch):
    import api
    d = tmp_path / "outputs" / "intelligence"
    d.mkdir(parents=True)
    for day, v in (("2026-10-15", 143.6), ("2026-10-16", 100.6), ("2026-10-17", 100.1)):
        (d / f"intelligence_{day}.json").write_text(json.dumps({"food_price_index": {"value": v}}))
    monkeypatch.setattr(api, "BASE_DIR", str(tmp_path))
    out = api.fpi_history(days=3650)
    assert [p["date"] for p in out["series"]] == ["2026-10-16", "2026-10-17"]
    assert "18 commodities" in out["methodology"]
