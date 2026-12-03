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


def test_zone_picks_its_own_movers_then_rotates_on_a_quiet_day():
    c = load()
    facts = [{"commodity": n} for n in c.COMMODITIES]               # nothing moved
    day = pd.Timestamp("2026-12-01")
    a, b = c.pick_for_zone(facts, set(), 0, day), c.pick_for_zone(facts, set(), 1, day)
    assert len(a) == c.N_PER_ZONE and a != b                        # zones don't all show the same pair
    assert c.pick_for_zone(facts, set(), 0, day + pd.Timedelta(days=1)) != a     # the rotation moves on
    facts[0].update(real_change_pct=-9.9, latest_real_price={"days_old": 8})
    facts[1].update(real_change_pct=40.0, latest_real_price={"days_old": 400})   # a 2023 change is not news
    facts[2].update(forecast_1_week={"change_pct": 3.0})
    assert c.move_size(facts[1]) == 0
    assert c.pick_for_zone(facts, set(), 0, day) == [c.COMMODITIES[0], c.COMMODITIES[2]]
    # a move in one of the zone's own commodities comes first
    assert c.pick_for_zone(facts, {c.COMMODITIES[2]}, 0, day)[0] == c.COMMODITIES[2]


ZONE = {"date": "01 December 2026", "zone": "North West", "states": ["Kano", "Kaduna"],
        "national_factors": {"fuel": {"petrol_ngn_per_litre_now": 1452, "month_now": "November 2026",
                                      "petrol_ngn_per_litre_3_months_before": 1370, "month_before": "August 2026",
                                      "change_pct": 6.0}},
        "commodities": [{"commodity": "Beans (white)", "forecast_1_week": {"change_pct": 3.2},
                         "price_factors": [],
                         "in_each_state": {"Kano": {"gap_vs_national_price_pct": -4.0,
                                                    "gap_basis": "estimate: no measured state price gap yet"}}}],
        "state_background": {"Kano": {"food_inflation": {"food_inflation_pct": 7.13,
                                                         "food_prices_change_in_the_month_pct": -4.11,
                                                         "month": "October 2026"},
                                      "weather": {"market_city": "Kano", "rain_mm_next_7_days": 12}}}}


def test_zone_template_tells_the_reasons_and_state_story_without_an_api_key(monkeypatch):
    c = load()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out, why = c.write_with_claude(ZONE)
    assert out is None and "not set" in why
    t = c.write_with_template(ZONE)
    assert set(t) == {"script"}                                     # script only, no article or caption
    s = t["script"]
    assert "Beans (white) is forecast to rise 3.2% next week" in s
    assert "Petrol now sells for N1,452 a litre, up from N1,370 in August" in s   # from-to, like a story
    assert "In Kano, food prices fell 4.1% in October, NBS says" in s
    assert "4% below the national price, an estimate" in s and "12 mm of rain" in s
    assert not any(w in s.lower() for w in ("because", "due to", "caused", "growing state"))
    assert c.check_numbers([s], ZONE) == []


def test_fuel_is_not_sold_as_the_reason_for_a_fall():
    c = load()
    z = dict(ZONE, commodities=[dict(ZONE["commodities"][0], forecast_1_week={"change_pct": -5.0})])
    s = c.write_with_template(z)["script"]
    assert "not what moved the price" in s


def test_nbs_state_table_is_read_and_checked(tmp_path):
    n = importlib.util.spec_from_file_location("nbs", os.path.join(ROOT, "pipeline", "fetch_nbs_state_cpi.py"))
    nbs = importlib.util.module_from_spec(n)
    n.loader.exec_module(nbs)
    states = ["Abuja"] + [f"State{i}" for i in range(36)]
    title = ["Table 5 Combined Urban And Rural State Consumer Price Index"] + [None] * 11
    months = [None, None, pd.Timestamp("2025-10-01"), None, pd.Timestamp("2026-09-01"), None,
              pd.Timestamp("2026-10-01"), None, "Annual Change", None, "Monthly Change", None]
    head = [None, "State"] + ["Food", "All Items"] * 5
    rows = [title, months, head]
    for i, st in enumerate(states):
        rows.append([None, st, 120, 125, 140, 141, 145, 146, 7.13 + i, 11.66, -4.11, 1.81])
    rows.append([None, "Note: Indices", None, None, None, None, None, None, None, None, None, None])
    path = tmp_path / "t.xlsx"
    pd.DataFrame(rows).to_excel(path, sheet_name="Table-5", header=False, index=False)
    out = nbs.parse_state_table(path.read_bytes())
    assert len(out) == 37 and "FCT" in set(out["state"]) and set(out["period"]) == {"2026-10-01"}
    assert out.iloc[1][["food_yoy", "food_mom"]].tolist() == [8.13, -4.11]
    bad = rows[:-2] + [rows[-1]]                                    # a state missing -> stop, don't publish
    pd.DataFrame(bad).to_excel(path, sheet_name="Table-5", header=False, index=False)
    try:
        nbs.parse_state_table(path.read_bytes())
        assert False, "a missing state must be rejected"
    except ValueError:
        pass


def test_nbs_catalog_lists_newest_report_first():
    n = importlib.util.spec_from_file_location("nbs", os.path.join(ROOT, "pipeline", "fetch_nbs_state_cpi.py"))
    nbs = importlib.util.module_from_spec(n)
    n.loader.exec_module(nbs)
    html = "".join(f'<span class="resource-info" id="{i}"> <i></i> {m} 2026 CPI Report </span> </div> '
                   f'<a target="_blank" href="https://x/catalog/154/download/{i}" title="t" data-filename="CPI_{m}.zip"'
                   for i, m in ((1440, "September"), (1441, "October")))
    r = nbs.list_reports(html)
    assert [x[1] for x in r] == ["October 2026", "September 2026"] and r[0][2].endswith("/download/1441")
