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
    assert "transport is a big share of its price. That adds to transport costs." in s
    assert "19.1% more than a year ago, down from 19.6%" in s and "estimate" in s
    assert not any(w in s.lower() for w in ("because", "due to", "caused"))
    assert c.check_numbers([s], FACT) == []


def test_a_factor_against_the_move_is_not_sold_as_its_reason():
    c = load()
    fall = dict(FACT, commodity=dict(FACT["commodity"], forecast_1_week={"change_pct": -5.0}))
    assert "not what moved the price" in c.write_with_template(fall)["script"]


def test_why_our_forecast_moves_says_the_rule_in_plain_words():
    c = load()
    master = pd.DataFrame({"commodity": "Sesame", "date": pd.to_datetime(["2026-05-04", "2026-11-23"]),
                           "price_ngn_mt": [1_200_000.0, 1_500_000.0], "data_source": "Agricome",
                           "record_type": "historical"})
    nat = {"food_inflation": {"food_inflation_now_pct": 19.13}}
    b = c.forecast_basis("Sesame", {"champion": {"method": "mix", "accuracy_4w": 93.1}}, {}, master,
                         pd.Timestamp("2026-12-01"), nat)
    assert "food inflation" in b["rule"] and "trend" in b["rule"]
    assert b["food_inflation_used_pct"] == 19.13 and b["real_price_change_last_6_months_pct"] == 25.0
    season = {"price_factors": [{"factor": "season", "price_effect_text": "Prices usually rise about 20% from December to March"}]}
    b = c.forecast_basis("Beans (white)", {"champion": {"method": "infl@0.5>season+infl"}}, season, master,
                         pd.Timestamp("2026-12-01"), nat)
    assert "creep up" in b["rule"] and "seasonal" in b["longer_term_rule"] and "20%" in b["seasonal_pattern"]
    assert c.forecast_basis("Ginger", {}, {}, master, pd.Timestamp("2026-12-01"), nat) is None


def test_a_seasonal_dip_inside_a_climb_is_explained_not_contradicted():
    c = load()
    f = dict(FACT["commodity"], forecast_1_week={"change_pct": -6.1}, forecast_3_months={"change_pct": 11.7},
             why_our_forecast_moves={"rule": "follows the seasonal pattern measured on this commodity's own real prices",
                                     "seasonal_pattern": "Prices usually rise about 20% from December to March"})
    s = c.write_with_template(dict(FACT, commodity=f))["script"]
    assert "usually been a dip before the price turns, so the forecast is up 11.7% over 3 months" in s
    assert "rise about 20%" not in s


def test_crop_calendar_and_festive_season():
    c = load()
    dec = c.crop_calendar("Ginger", pd.Timestamp("2026-12-01"))
    assert dec["harvest_now"] and dec["main_harvest"] == "November to February" and "festive_season" in dec
    jul = c.crop_calendar("Sesame", pd.Timestamp("2026-07-01"))
    assert jul["harvest_now"] is False and "lean_season" in jul and "festive_season" not in jul
    assert "main_harvest" not in c.crop_calendar("Wheat", pd.Timestamp("2026-12-01"))   # wheat months unsure


def test_afex_uses_weekly_averages_not_one_noisy_day(tmp_path, monkeypatch):
    c = load()
    days = pd.date_range("2026-10-26", "2026-11-27", freq="B")
    prices = [300_000.0] * 5 + [400_000.0] * (len(days) - 10) + [480_000.0, 520_000.0, 260_000.0, 480_000.0, 460_000.0]
    pd.DataFrame({"as_of_date": days.strftime("%Y-%m-%d"), "mansa_commodity": "maize", "price_type": "exchange",
                  "price_ngn_mt": prices}).to_csv(tmp_path / "afex_prices.csv", index=False)
    monkeypatch.setattr(c, "RAW", str(tmp_path))
    a = c.afex_prices("Maize (white)", pd.Timestamp("2026-12-01"))
    assert a["average_last_week_ngn_per_tonne"] == 440_000 and a["average_4_weeks_before_ngn_per_tonne"] == 300_000
    assert a["product"] == "white maize" and c.afex_prices("Wheat", pd.Timestamp("2026-12-01")) is None
    # AFEX maize is white maize: never quoted for yellow maize (audit 12 Dec 2026, D3)
    assert c.afex_prices("Maize (yellow)", pd.Timestamp("2026-12-01")) is None


def test_afex_script_skips_suspect_other_grade_and_frozen_prices(tmp_path, monkeypatch):
    c = load()
    days = pd.date_range("2026-10-26", "2026-11-27", freq="B")
    rows = []
    for slug in ("cocoa", "ginger", "sesame", "soybean"):
        for i, d in enumerate(days):
            # sesame never changes (a standing listing); the others move daily
            price = 2_300_000.0 if slug == "sesame" else 500_000.0 + 1_000 * i
            rows.append({"as_of_date": d.strftime("%Y-%m-%d"), "mansa_commodity": slug,
                         "price_type": "exchange", "price_ngn_mt": price})
    pd.DataFrame(rows).to_csv(tmp_path / "afex_prices.csv", index=False)
    monkeypatch.setattr(c, "RAW", str(tmp_path))
    when = pd.Timestamp("2026-12-01")
    assert c.afex_prices("Cocoa", when) is None          # suspect (afex_median.AFEX_SUSPECT)
    assert c.afex_prices("Ginger", when) is None         # different grade
    assert c.afex_prices("Sesame", when) is None         # frozen listing
    assert c.afex_prices("Soybeans", when)["product"] == "soybean"


def test_nbs_price_groups_are_read_and_checked():
    n = importlib.util.spec_from_file_location("nbs", os.path.join(ROOT, "pipeline", "fetch_nbs_cpi_groups.py"))
    nbs = importlib.util.module_from_spec(n)
    n.loader.exec_module(nbs)
    import io
    heads = ["All Items", "Imported Food", "Food", "Farm Produce", "Energy", "Transport"]
    rows = [["Table 2 Composite Consumer Price Index (Base: 2024 = 100)"] + [None] * 7,
            [None, None] + heads, ["Weights", None] + [100] * 6]
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    for y in (2025, 2026):
        for i, m in enumerate(months[:10] if y == 2026 else months):
            rows.append([y if i == 0 else None, m] + [100 + i + (y - 2025) * 12] * 6)
    buf = io.BytesIO()
    pd.DataFrame(rows).to_excel(buf, sheet_name="Table2", header=False, index=False)
    out = nbs.parse_groups(buf.getvalue())
    assert set(out["group"]) == {"All items", "Imported food", "Food", "Farm produce", "Energy", "Transport"}
    assert out["period"].max() == "2026-10-01" and len(out) == 22 * 6
    rows[1][6] = "Diesel"                                           # a renamed column stops it, no guessing
    buf = io.BytesIO()
    pd.DataFrame(rows).to_excel(buf, sheet_name="Table2", header=False, index=False)
    try:
        nbs.parse_groups(buf.getvalue())
        assert False, "a missing group must be rejected"
    except ValueError:
        pass
    html = "".join(f'<span class="resource-info" id="{i}"> <i></i> {m} 2026 CPI Report </span> </div> '
                   f'<a target="_blank" href="https://x/catalog/154/download/{i}" title="t" data-filename="CPI_{m}.zip"'
                   for i, m in ((1440, "September"), (1441, "October")))
    assert [x[1] for x in nbs.list_reports(html)] == ["October 2026", "September 2026"]
