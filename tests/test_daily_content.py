import importlib.util
import os

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load():
    spec = importlib.util.spec_from_file_location("content", os.path.join(ROOT, "pipeline", "21_daily_content.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


FACTS = {"featured": [{"commodity": "Ginger", "real_change_pct": -9.9,
                       "latest_real_price": {"price_ngn_per_tonne": 6400000, "week_of": "23 Nov 2026"},
                       "price_factors": [{"factor": "fuel", "reading": "Petrol N1,452/litre", "change": "Up 6% in 3 months"}]}]}


def test_numbers_from_the_fact_sheet_pass_in_any_usual_format():
    c = load()
    text = ("Ginger fell 9.9% (about 10%) to ₦6.4 million a tonne, N6,400 per kg, in the week of 23 Nov 2026. "
            "Petrol is N1,452 a litre, up 6% in 3 months.")
    assert c.check_numbers([text], FACTS) == []


def test_a_number_not_in_the_fact_sheet_is_caught():
    c = load()
    bad = c.check_numbers(["Ginger fell 12% to ₦5.9 million; petrol is N1,600."], FACTS)
    assert set(bad) == {"12%", "₦5.9 million", "N1,600"}
    # a price figure can't pass as a percentage, nor a percentage as a price
    assert c.check_numbers(["up 1,452%"], FACTS) == ["1,452%"]


def test_quiet_day_still_features_three_plus_one_rotating():
    c = load()
    facts = [{"commodity": n} for n in c.COMMODITIES]               # nothing moved
    movers, rotating = c.pick(facts, pd.Timestamp("2026-12-01"))
    assert len(movers) == 3 and rotating not in movers and len(set(movers)) == 3
    tomorrow = c.pick(facts, pd.Timestamp("2026-12-02"))[1]
    assert tomorrow != rotating                                     # the rotation moves on


def test_biggest_moves_are_featured_and_old_changes_are_not_news():
    c = load()
    facts = [{"commodity": n} for n in c.COMMODITIES]
    facts[0].update(real_change_pct=-9.9, latest_real_price={"days_old": 8})
    facts[1].update(real_change_pct=40.0, latest_real_price={"days_old": 400})   # a 2023 change
    facts[2].update(forecast_1_week={"change_pct": 3.0})
    movers, _ = c.pick(facts, pd.Timestamp("2026-12-01"))
    assert movers[:2] == [c.COMMODITIES[0], c.COMMODITIES[2]]
    assert c.move_size(facts[1]) == 0          # may still fill a quiet slot from the rotation, not as a move


def test_template_writes_without_an_api_key(monkeypatch):
    c = load()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out, why = c.write_with_claude(FACTS)
    assert out is None and "not set" in why
    facts = {"date": "01 December 2026", "featured": FACTS["featured"],
             "all_commodities": [{"commodity": "Wheat", "labels": ["no real price in the last 45 days: "
                                                                   "today's starting price is an estimate"]}]}
    t = c.write_with_template(facts)
    assert "Ginger" in t["script"] and "estimate" in t["article"]
    assert c.check_numbers([t["script"], t["article"]], facts) == []
