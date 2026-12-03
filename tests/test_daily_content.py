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


def test_one_random_commodity_a_day_and_each_once_before_any_repeat():
    c = load()
    n = len(c.COMMODITIES)
    start = pd.Timestamp("2026-12-01")
    cycle_start = start - pd.Timedelta(days=start.toordinal() % n)            # first day of a shuffle
    picks = [c.commodity_of_the_day(cycle_start + pd.Timedelta(days=i)) for i in range(n)]
    assert sorted(picks) == sorted(c.COMMODITIES)                          # every commodity once
    assert picks != list(c.COMMODITIES)                                    # shuffled, not the list order
    assert c.commodity_of_the_day(start) == c.commodity_of_the_day(start)  # a re-run picks the same


FACT = {"date": "01 December 2026",
        "commodity": {"commodity": "Beans (white)", "forecast_1_week": {"change_pct": 3.2},
                      "labels": ["no real price in the last 45 days: today's starting price is an estimate"],
                      "price_factors": [{"factor": "fuel", "why_it_matters": "Bulky and moved long distances by "
                                         "road, so transport is a big share of its price"}]},
        "national_factors": {"fuel": {"petrol_ngn_per_litre_now": 1452, "month_now": "November 2026",
                                      "petrol_ngn_per_litre_3_months_before": 1370, "month_before": "August 2026",
                                      "change_pct": 6.0},
                             "food_inflation": {"food_inflation_now_pct": 19.13, "food_inflation_month_before_pct": 19.59}}}


def test_template_tells_the_story_without_an_api_key(monkeypatch):
    c = load()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out, why = c.write_with_claude(FACT)
    assert out is None and "not set" in why
    t = c.write_with_template(FACT)
    assert set(t) == {"script"}                                     # script only, no article or caption
    s = t["script"]
    assert s.startswith("Beans (white) is forecast to rise 3.2% next week. So why is this happening?")
    assert "Petrol now sells for N1,452 a litre, up from N1,370 in August" in s       # from-to, like a story
    assert "transport is a big share of its price, so that adds to transport costs" in s
    assert "19.1% more than a year ago, down from 19.6%" in s and "estimate" in s
    assert not any(w in s.lower() for w in ("because", "due to", "caused"))
    assert c.check_numbers([s], FACT) == []


def test_a_factor_against_the_move_is_not_sold_as_its_reason():
    c = load()
    fall = dict(FACT, commodity=dict(FACT["commodity"], forecast_1_week={"change_pct": -5.0}))
    assert "not what moved the price" in c.write_with_template(fall)["script"]
