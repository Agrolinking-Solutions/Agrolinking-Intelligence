# Agrolinking Commodity Intelligence API

**Live URL:** `https://pis-api.agrolinking.com`

**Interactive Docs:** `https://pis-api.agrolinking.com/docs`

**API Version:** 2.1.0 | **Last Updated:** September 2026

> Moved off Render at the end of September 2026 because of cost — now on
> a VPS, served via `pis-api.agrolinking.com` (and the web frontend at
> `pis.agrolinking.com`) with proper HTTPS. See
> [FIXES_AND_IMPROVEMENTS.md](FIXES_AND_IMPROVEMENTS.md) for the full
> record of the move. Railway, used even earlier than Render, has been
> fully decommissioned and no longer resolves at all.

All responses are JSON. All prices in NGN/MT unless otherwise stated. CORS is limited to the Agrolinking websites (`CORS_ALLOWED_ORIGINS` in `api.py`); see [SECURITY.md](SECURITY.md).

---

## Infrastructure

| Component | Service | URL | Status |
|---|---|---|---|
| API | VPS | pis-api.agrolinking.com | Live — HTTPS |
| Web frontend | VPS | pis.agrolinking.com | Live |
| Dashboard | Streamlit Cloud | agrolinking-intelligence-f8qq4uhupaax2qny8rpcpx.streamlit.app | Live |
| Daily pipeline | GitHub Actions | Runs 04:17 UTC (05:17 Lagos) daily, backup slots 06:43, 08:23, 10:37 UTC | Active |

**Deploy note:** the VPS auto-deploys on every push to `main`, same workflow as Render before it.

---

## Endpoint Directory

### V1 — Core Data
| Method | Endpoint | Description |
|---|---|---|
| GET | / | Health check and full endpoint directory |
| GET | /health | Dedicated health check for monitoring |
| GET | /summary | Dashboard hero card — accuracy, error, run date |
| GET | /commodities | All 18 live prices with daily change and validation |
| GET | /forecasts/latest | Full forecast all commodities. Optional ?horizon= filter |
| GET | /forecasts/{commodity} | Single commodity 6-horizon forecast with weekly series |
| GET | /forecasts/{commodity}/{horizon} | Chart-ready weekly series with confidence bands |
| GET | /zonal/latest | All zonal and state prices |
| GET | /zonal/{commodity} | State-level prices with best sourcing intelligence |
| GET | /alerts/latest | WhatsApp/email ready daily broadcast text |

### V2 — Intelligence Layer
| Method | Endpoint | Description |
|---|---|---|
| GET | /prices/kg | All 18 prices in NGN/kg (Eggs in NGN/crate) |
| GET | /prices/kg/{commodity} | Single commodity NGN/kg |
| GET | /index/food | Food Price Index (base 2025=100) with MoM change |
| GET | /index/volatility | 30-day rolling volatility index per commodity |
| GET | /outlook/30d | Aggregate 30-day price outlook + per commodity |
| GET | /confidence | Model confidence scores per commodity |
| GET | /movers | Biggest riser and faller today |
| GET | /alerts/early-warning | Latest real price vs its 3-month average: Severe/High/Watch/Normal/Below Average (WFP alert thresholds, not the ALPS method) |
| GET | /shortage-surplus | Shortage/surplus score 0-100 per commodity, from real prices (commodities without a recent real price in not_scored) |
| GET | /seasonality/{commodity} | Monthly seasonality profile: the same seasonal pattern the forecast line uses (100 = usually cheapest month, 0 = dearest) |
| GET | /spreads | State price high/low spread per commodity |
| GET | /arbitrage | Net arbitrage per kg after freight, between states with a measured price gap only; road distance as /routes (others in not_computed) |
| GET | /arbitrage/{commodity} | Single commodity arbitrage detail |
| GET | /intelligence/latest | Full intelligence bundle — all metrics in one call |
| GET | /supply | Supply availability per zone (Shortage/Tight/Balanced/Surplus, same bands as /shortage-surplus) |
| GET | /supply/{zone} | Supply availability for specific zone |
| GET | /routes | All state-to-state distances and freight costs |
| GET | /routes/{origin}/{destination} | Route detail with viable commodities |

### V3 — History, Alerts, Meta
| Method | Endpoint | Description |
|---|---|---|
| GET | /history/{commodity} | Historical price series from 2016. ?days=90 or ?from_date= |
| GET | /history/compare | Multi-commodity comparison with indexed values |
| GET | /history/fpi | Historical Food Price Index series, from 16 Oct 2026 (real 2025 base prices) |
| GET | /history/{commodity}/candles | Price candles (open/high/low/close) from observed prices only. ?period=week or month, ?days=365, ?state= |
| GET | /alerts/saved | List all saved price threshold alerts |
| POST | /alerts/saved | Create a price threshold alert |
| DELETE | /alerts/saved/{alert_id} | Delete a saved alert |
| GET | /alerts/check | Check all alerts against current prices |
| GET | /factors | DEPRECATED - use /drivers. Kept in the same shape for existing calls |
| GET | /meta | Platform metadata, source counts, field documentation |
| GET | /drivers | Price-driver cards for every commodity (weather, season, fuel, exchange rate, inflation, world price) |
| GET | /drivers/{commodity} | Price-driver cards for one commodity |
| GET | /weather/today | Today's weather report |
| GET | /weather/{commodity} | 7-day weather card for one commodity's growing areas |
| GET | /farm-prices | NGN/kg for the AgLens farm crops (tomato, pepper, onion, sweet potato...) |
| GET | /farm-prices/{crop} | One farm crop's price |
| GET | /accuracy | Forecast accuracy: backtest, weekly fair test and live record, each next to "price holds" |
| GET | /checks | Daily ok / check / problem checks for each commodity's data and forecast |
| GET | /crosscheck | Our prices vs independent prices (AFEX, web wholesale): agree / check / disagree |
| GET | /export-prices | What buyers abroad pay: EU import prices, West African market prices. ?region=EU or West Africa |
| GET | /export-prices/{commodity} | One commodity abroad: 24 months' history and each zone state's cost to the port or border. ?state= |

**Valid horizons:** daily | weekly | 2_weeks | monthly | 3_months | 6_months

---

## Key Endpoints — Request & Response Examples

### GET /commodities
```
GET https://pis-api.agrolinking.com/commodities
```
```json
{
  "count": 18,
  "as_of": "2026-08-06",
  "commodities": [
    {
      "commodity": "Rice (local)",
      "price_ngn_mt": 1337074,
      "price_per_unit": 1337.07,
      "unit": "NGN/kg",
      "day_change_pct": 0.09,
      "day_change_kind": "forecast",
      "day_change_note": null,
      "forecast_price": 1351709,
      "validation_status": "validated",
      "within_target": true,
      "currency": "NGN"
    }
  ]
}
```

### Fields added 3 Nov 2026 (what the website should show)

All additions; nothing existing was removed or renamed.

| Field | Where | Values | Show |
|---|---|---|---|
| `day_change_kind` | /commodities, /prices/kg, /prices/kg/{c}, zonal commodity view | `"revision"`, `"new real price"`, `"forecast"`, `null` | For `"revision"`, label the change "data correction" (it is not a market move) and leave it out of any movers list. `/movers` already leaves revisions out. |
| `day_change_note` | /commodities | text or `null` | Tooltip for a revision, e.g. "the real price the last update was built from (N1,352,040, week of 2026-10-19) has been withdrawn". |
| `validation.status` | /forecasts/latest, /forecasts/{c} | `"validated"`, `"unchecked"` | For `"unchecked"`, `within_target` is `null`: show "Not checked - no recent real price", not "No". `validation.note` says how old the newest real price is. Also `validation_status` on /commodities. |
| `fair_test` | /accuracy, per commodity | `1_month` ... `6_months`, `price_holds_1_month`, `in_range_pct_1_month`, `test_points_1_month`, `verdict`, `issues` | The honest accuracy figure (weekly replay of history as forecasts are really made). Quote this rather than `backtest`. `fair_test_summary` / `fair_test_updated` sit at the top level. |
| `in_range_pct`, `ranges_scored`, `price_holds_pct`, `direction_scored` | /accuracy `live` blocks | numbers | How often the real price fell inside the range we showed (aim 80%). `direction_hit_pct` now counts only forecasts that called a move, so it is `null` for commodities whose forecast is "price holds". |

### Field added 5 Nov 2026

| Field | Where | Values | Show |
|---|---|---|---|
| `start_from` | /forecasts/latest, /forecasts/{c} | `null`, or `{price, date, source: "Sibling_estimate", note}` | Set when the commodity has no recent real price of its own and the forecast starts from an estimate: today only Yellow maize (white maize's real price x 1.023 - AFEX's maize is white maize). Show "Estimated from white maize" next to the price, with `note` as the tooltip. `start_is_estimate` is `true`; `latest_real_price` stays the commodity's own (Jan 2023). History points from it have `source: "estimate"`. |

### Changes 9 Nov 2026 (accuracy figures)

All additions; nothing existing was removed or renamed. The numbers themselves change: some go down, because they are now measured more strictly.

| Field | Where | Values | Show |
|---|---|---|---|
| `real_prices` | /accuracy `live` blocks | number | How many distinct real prices the live figure rests on. Forecasts made on consecutive days share one real price, so `scored` overstates the evidence (301 forecasts were 27 prices). Show "N real prices", not "N scored". |
| live `accuracy_pct`, `in_range_pct` | /accuracy `live` blocks | numbers | A forecast is now only checked against a real price dated after the day it was made. Before, some 1-week forecasts were checked against their own starting price: 1-week 91.0% becomes 88.8%, range 48% becomes 39%. |
| `verified_accuracy`, `verified_accuracy_pct` | /summary, /meta `accuracy` | e.g. `"5/16"` | A commodity whose latest real price is over 12 weeks old (was 52) is left out: Wheat now, as well as Yellow maize. Show "16 of 18 measured" rather than a bare "5/16". |
| `fair_test_summary.left_out_no_recent_real_price` | /accuracy | list | Commodities left out of the fair-test summary for the same reason; their per-commodity `fair_test` is still there. |

Second batch (the goal is now 95% at **1 week and 1 month**; every test forecast starts only from prices that had reached us by then - WFP ~4 weeks late, FEWS NET ~6, Agricome ~2). The 1-month headline drops to about 88-89%; that is the honest starting point, not a fault.

| Field | Where | Values | Show |
|---|---|---|---|
| `verified_accuracy_1_week_pct`, `verified_accuracy_1_week` | /summary | e.g. `91.2`, `"2/16"` | Show next to the 1-month figure: "1 week 91.2% · 1 month 88.5%". |
| `price_holds_1_week_pct`, `price_holds_1_month_pct` | /summary, /meta `accuracy` | numbers | Accuracy of simply keeping today's price - the bar our forecast has to beat. Show it under our figure, e.g. "price holds: 91.1%". |
| `commodities_measured` | /summary (number), /meta `accuracy` (e.g. `"16 of 18"`) | | Use this for "16 of 18 measured". |
| `mean_1_week_pct`, `commodities_at_95_pct_1_week` | /meta `accuracy` | | Same figures as /summary, for the sidebar/footer. |
| `backtest.1_week`, `backtest.price_holds_1_week`, `backtest.price_holds_1_month`, `backtest.test_points_1_week` | /accuracy, per commodity | numbers | Per-commodity 1-week figure and the "price holds" bar. |
| `fair_test.1_week`, `fair_test.price_holds_1_week`, `fair_test.in_range_pct_1_week` | /accuracy, per commodity | numbers | The same from the weekly fair test (updated Mondays). |
| forecast ranges (`lower_ci`, `upper_ci`) | /forecasts* | numbers | Wider than before, mostly at 1 week: they aim to hold the real price 8 times in 10 and held it 4 times in 10. Draw them as they come. |
| `model_confidence` | /summary | number | The 1-month figure under an older name; since 10 Nov 2026 it is set from `verified_accuracy_pct`, so the two can't differ. Kept so nothing breaks. Don't show it as a separate measure. |

### Change 10 Nov 2026 (WFP months still filling in)

| Field | Where | Values | Show |
|---|---|---|---|
| history point `source`, `last_real_source`, source legend | price history, /forecasts* | `"provisional"` / `WFP_provisional` | Now also used for a recent WFP month that only some markets have reported (November 2026: 14 of ~19), not only for the thin first days of a month. Today all nine WFP commodities' November price is provisional. Show it as a real price with a "provisional" tag; it changes when WFP completes the month. Legend text updated. |

### Field added 17 Nov 2026 (what the forecast line assumes)

| Field | Where | Values | Show |
|---|---|---|---|
| `forecast_basis` | /forecasts/latest, /forecasts/{c} | text or `null`: "Price holds at the latest real price", "Rises with food inflation", "Follows the recent price trend", "Half the recent price trend, half food inflation", "Follows the usual seasonal pattern", "Usual seasonal pattern plus food inflation"; a long-range blend adds "; after 3 months, moving to: ..." | A short label under the forecast chart, e.g. "Forecast basis: rises with food inflation". Most sloped lines are an inflation drift, not a call on that market, and the label says so. `null` when the forecast isn't from the live method. From 17 Nov, Sesame and Hibiscus use a sloped line when it is as accurate as a flat one ("Half the recent price trend, half food inflation"). |

### Change 12-14 Dec 2026: forecast dates count from today (the flat lines below were replaced on 14 Dec - next section)

| Field | Where | Before | Now |
|---|---|---|---|
| `last_known_date`, `last_known_price` | /forecasts* | the Monday of this week and the forecast's value then | today (the run date) and today's price on the forecast line, the same as `today_price` |
| horizon `dates`, `forecast_end.date` | /forecasts* | counted from that Monday: on Saturday 12 Dec "daily" was 8 Dec, "weekly" 14 Dec, "monthly" 6 Jan | counted from today: "daily" is tomorrow, "weekly" today + 7 days, "monthly" + 30, "3_months" + 90, "6_months" + 180 |
| `pct_change_from_today` | /forecasts* | change from that Monday's value | change from today's price |
| `forecast_basis`, `method` (/accuracy) | /forecasts*, /accuracy | sloped lines for most commodities | "Price holds at the latest real price" / `naive` for 15 of 18: no tested method beat holding the price on later prices (audit F3). Their lines are flat; show the range band prominently, it is the forecast's message. Beef, goat and eggs keep "Rises with food inflation" / `infl@0.5` (half of food inflation, about +0.7% a month), approved by John on 14 Dec 2026. Any other method comes back only after his review. |

Nothing to change in the page if it reads these fields; a page that labels the first forecast point "today" should label it "tomorrow".

### Change 14 Dec 2026: forecast lines rise and fall; new `outlook` field; history candles

The flat lines of 12-14 Dec are replaced (John: a flat line gives no decision). Every forecast line now follows the recent real-price trend for up to 3 months plus the commodity's usual seasonal rises and falls; shop prices (beef, goat, eggs, dried fish) follow half of food inflation plus their seasonal pattern. In the fair test since 2016 this is more accurate than holding the price: 1 week 91.7% vs 91.4%, 1 month 89.2% vs 89.0%, 6 months 77.2% vs 76.6%. Week-to-week zig-zags are NOT forecast - nobody can know them, and drawing them would invent highs and lows; the range band shows how far prices usually stray.

| Field | Where | Values | Show |
|---|---|---|---|
| `forecast_basis` | /forecasts/latest, /forecasts/{c} | "Recent price trend, then the usual seasonal rises and falls" (14 commodities) or "Rises with food inflation, with the usual seasonal rises and falls" (beef, goat, eggs, dried fish) | Label under the chart, as before. |
| `outlook.overall_direction`, `overall_label`, `overall_change_pct` | same | "up" / "down" / "flat"; "Bullish (rising)" / "Bearish (falling)" / "Steady"; % change over 6 months | Headline badge, e.g. "6-month outlook: Bullish (+9.2%)". |
| `outlook.now` | same | `{direction, label, until}` | "Rising until 3 Mar" next to today's price. |
| `outlook.phases` | same | list of `{from, to, from_price, to_price, change_pct, direction, label}` covering today to 6 months | Colour the forecast line by phase (rising green, falling red, steady grey) and mark each turn. |
| `outlook.expected_high`, `outlook.expected_low` | same | `{date, price, pct_from_today}` | Markers on the line: "Expected high: Aug, N1.05M". |
| `outlook.pattern_from` | same | "its own real prices", "EU import prices from Nigeria (Eurostat)", "the crop calendar (estimated)" or `null` | Small print: "Seasonal pattern from ...". When it says "estimated" (hibiscus, soybeans) show it as an estimate. `null` = no seasonal pattern (wheat: trend only). |
| `outlook.note` | same | text | Tooltip on the phases. |

**GET /history/{commodity}/candles?period=week|month&days=365&state=** - market-style candles for the history part of the chart, built only from observed prices (real, WFP provisional, cross-checked web). Each candle: `period_start`, `period_end`, `open` (the previous candle's close, as on a market chart), `high`, `low`, `close`, `direction`, `change_pct`, `n_obs`, `gap_before` (periods with no price in between), `source`, `kind`. No candle where no price was observed - draw a gap, not a made-up candle. Use `period=week` for the Agricome crops, sorghum and white maize (about one price a week), `period=month` for beans, rice, meat, fish and eggs (WFP: one a month). Draw the forecast as the line + band from /forecasts/{c} after the last candle.

### Changes 21 Dec 2026 (review fixes)

Mostly labels; one field's meaning is narrowed (`start_is_estimate`). Nothing was removed.

| Field / endpoint | What changed | Show |
|---|---|---|
| `start_is_estimate` | Now `true` only when the forecast starts from an estimate rather than the commodity's own real price - today only yellow maize (see `start_from`). It used to be `true` for every commodity every day (the latest real price is always older than today), so every price looked estimated. | Show "Estimated" only when it is `true`. |
| `carried_forward_days` (new) | Days from the latest real price to today along the forecast line (0 = today's price is a real price). What `start_is_estimate` used to mean. | Optional: "Latest real price N days ago". |
| `forecast_start` | Now the first forecast day (today + 1); it was next Monday. | - |
| Forecast ranges (`lower_ci`/`upper_ci`) | Worked out for each day. Tomorrow's range used to depend on the weekday (on a Monday 1/7 of the week's range, on a Sunday all of it). The line itself moves by under 0.1%. | No change needed. |
| `outlook` | Runs to 180 days, so `overall_change_pct` equals the 6_months horizon's change; `expected_low`/`expected_high` can be today's price (`pct_from_today` 0) when the line only rises/falls. | No change needed. |
| /forecasts/latest, /zonal/{c} | Always read the published files. On the server they could come from the database, which lacked `forecast_basis`, `outlook`, `latest_real_price`, `start_from` and the validation `note`. | The yellow maize "estimated" label and the outlook now always arrive. |
| `validation.reference_price`, `error_after_pct`, /commodities `validation_error`, /summary `validation_gap_pct` | `null` (not 0) when the forecast is "unchecked": 0 read as "checked and spot on". | Hide the error when `null`. |
| /zonal/{c} `best_sourcing` | New `best_buy_is_estimate`, `highest_is_estimate`, `states_measured`. Today most "best buys" are between two guessed state gaps. | When `best_buy_is_estimate` is true, say "estimated" or hide the best-buy card. |
| /seasonality/{c} | Now the same seasonal pattern the forecast line uses (own real prices, else EU import prices, else the crop calendar), with `data_source`, `is_estimate` and `usual_swing_pct`. The hand-typed table it served disagreed with the forecasts (e.g. beans "harvest" in June-August). Wheat has no pattern (all months 50). | Show `data_source`; when `usual_swing_pct` is under 5 the seasons barely matter. |
| /supply | Labels use the /shortage-surplus bands: Shortage under 30, Tight 30-44, Balanced 45-64, Surplus 65+ (it had no "Shortage" and put 31-64 in Balanced). `summary.shortage` added. | Add a Shortage colour. |
| /history ?resolution=weekly/monthly, /history/compare weekly | Each point is dated by the period's first day (weekly points were dated the coming Sunday, so the newest was in the future) and averages only its strongest source (a "real" December point included today's model price). | No change needed. |
| /shortage-surplus?commodity= | Returns the commodity's proper name as the key; a commodity without a recent real price returns its `not_scored` reason instead of 404. | - |
| /alerts/latest text | "rising/falling" uses the same 0.5% threshold as everywhere else (it was 1.5%). | - |
| /routes, /routes/{o}/{d}, /arbitrage `distance_km` | All 66 state pairs now have a real road distance (rome2rio driving distance); `method` is always `direct`. Pairs used to be estimated through Kano (`estimated_via_hub`), e.g. Kaduna-Oyo 1,055 km against a real 647, and 10 listed pairs were over 15% off. Freight and net margins change with them. | No change needed; `estimated_via_hub` no longer appears. |
| /arbitrage, /zonal Beans (red) | Oyo's measured red-beans price gap is dropped (it compared two bean varieties): Oyo red beans are now an estimated state price, and the Oyo-to-Lagos "deal" (NGN 487/kg) is gone. | - |
| Beans (white/red), Rice (local/foreign) `last_real_date`, `last_real_source` | Can now be a month-end FEWS NET price (`FEWS_NET`), about 3 weeks after the month and before WFP's: on 21 Dec, 30 Nov 2026. | Show the source name as given. |
| /accuracy `backtest.test_points_1_month` (new) | Same number as `test_points` (kept), named like the fair-test block's `test_points_1_month`. | Optional. |
| Source name for `FEWS_NET` (real-data summary, /history `source`) | "FEWS NET market monitor" (was "... (via FAO)"); the description covers both feeds (weekly via FAO, monthly from its own API). | - |

### GET /export-prices/{commodity} (new, 5 Nov 2026)

Prices abroad for one commodity (unit NGN/t). The response has the commodity's `export_allowed` and `export_note`, its `national_price_ngn_t`, and a list of `destinations`. Each destination has these fields:

| Field | Show |
|---|---|
| `region`, `country`, `market`, `product`, `price_type`, `period`, `months_old`, `source` | Where the price is from, what product it is, and which month it covers. EU prices are `import value (CIF, EU border)`: landed in the EU, about 10 weeks old. |
| `price_local_t`, `currency`, `price_ngn_t`, `volume_t` | The price in its own currency (EUR, XOF or XAF per tonne) and in naira at today's CBN rate (`fx` at the top level). `volume_t` is the EU tonnage traded that month. |
| `compared`, `note` | When `compared` is false, show the price as information only, with `note`. Reasons: export prohibited (maize, beans, rice), a different product (cashew kernels), a retail price, or more than 6 months old. `gap_vs_national_pct` and `by_state` are then empty. |
| `gap_vs_national_pct` | The price abroad against today's Nigerian national price. |
| `by_state[]` | One row per zone state, cheapest at the exit first. Each row gives `buy_price_ngn_t` and `buy_price_basis` (`measured`, `estimated` or `field quote`), the `exit` and `distance_km`, `freight_ngn_t` (always an estimate), `cost_at_exit_ngn_t`, and `room_ngn_t` / `room_pct` (what is left for export charges, sea freight or border costs, and margin). Label estimated values as estimates. |
| `cheapest_state` | `{state, cost_at_exit_ngn_t, buy_price_basis, note}`. When `note` is set, the ranking rests on estimated state prices, so show it. |
| `history[]` | `{period, price_local_t, price_ngn_t, volume_t}`. `price_ngn_t` uses each month's own exchange rate. |

`/export-prices` returns the same fields for every commodity, without `by_state` and `history`.

### GET /forecasts/{commodity}/{horizon}
```
GET /forecasts/Rice%20(local)/monthly
GET /forecasts/Maize%20(white)/3_months
GET /forecasts/Ginger/6_months
```
Returns `weekly_series` array — drop directly into Chart.js, Recharts, or D3:
```json
{
  "commodity": "Rice (local)",
  "horizon": "monthly",
  "forecast_price_ngn": 1351709,
  "pct_change": 1.1,
  "direction": "up",
  "weekly_series": [
    {"date": "2026-08-09", "price": 1340000, "lower_ci": 1280000, "upper_ci": 1400000},
    {"date": "2026-08-16", "price": 1345000, "lower_ci": 1285000, "upper_ci": 1408000}
  ]
}
```

### GET /factors?commodity=Rice%20(local) (deprecated - use /drivers)
```json
{
  "commodity": "Rice (local)",
  "overall_pressure": "Neutral",
  "factors": {
    "rainfall_season":  {"rating": "Low",  "note": "Harvest season — good supply"},
    "fuel_transport":   {"rating": "Mid",  "note": "Fuel prices stable"},
    "fx_import_parity": {"rating": "Mid",  "note": "Import parity stable — NGN/USD relatively stable (+0.7%)"},
    "harvest_supply":   {"rating": "Low",  "note": "Surplus (score=69)"},
    "policy_tariffs":   {"rating": "High", "note": "50% import levy active"}
  }
}
```

### GET /history/{commodity}?days=90
```
GET /history/Rice%20(local)?days=90
GET /history/Ginger?from_date=2026-01-01
GET /history/compare?commodities=Rice%20(local),Wheat&days=180
```

### POST /alerts/saved
```
POST /alerts/saved?commodity=Rice%20(local)&threshold_price=1500000&direction=above
Authorization: Bearer <Google ID token of the signed-in user>
```
```json
{
  "message": "Alert created successfully.",
  "alert": {
    "id": 42,
    "commodity": "Rice (local)",
    "threshold_price": 1500000,
    "direction": "above",
    "active": true
  }
}
```

---

## Commodity Name Reference

| URL-encoded | Display Name |
|---|---|
| Hibiscus | Hibiscus |
| Sesame | Sesame |
| Ginger | Ginger |
| Cocoa | Cocoa |
| Soybeans | Soybeans |
| Cashew%20Nuts | Cashew Nuts |
| Sorghum | Sorghum |
| Beans%20(white) | Beans (white) |
| Beans%20(red) | Beans (red) |
| Maize%20(white) | Maize (white) |
| Maize%20(yellow) | Maize (yellow) |
| Wheat | Wheat |
| Rice%20(local) | Rice (local) |
| Rice%20(foreign) | Rice (foreign) |
| Meat%20(beef) | Meat (beef) |
| Meat%20(goat) | Meat (goat) |
| Fish%20(dried) | Fish (dried) |
| Eggs | Eggs |

---

## Zones and States

| Zone | States |
|---|---|
| North West | Kano, Kaduna |
| North Central | Plateau, Kogi |
| North East | Adamawa, Borno |
| South West | Oyo, Lagos |
| South East | Anambra, Imo |
| South South | Rivers, Delta |

---

## Frontend Integration Examples

### Homepage hero widget
```javascript
const res  = await fetch('https://pis-api.agrolinking.com/summary');
const data = await res.json();
// data.commodities_tracked, data.verified_accuracy, data.avg_model_error_pct
```

### Live price cards
```javascript
const res  = await fetch('https://pis-api.agrolinking.com/commodities');
const data = await res.json();
data.commodities.forEach(c => {
  console.log(c.commodity, c.price_ngn_mt, c.day_change_pct);
});
```

### Forecast chart
```javascript
const res  = await fetch('https://pis-api.agrolinking.com/forecasts/Rice%20(local)/monthly');
const data = await res.json();
const labels = data.weekly_series.map(p => p.date);
const prices = data.weekly_series.map(p => p.price);
// Pass to Chart.js, Recharts, or D3
```

### Nigeria map widget
```javascript
const res  = await fetch('https://pis-api.agrolinking.com/zonal/Rice%20(local)');
const data = await res.json();
const states = data.state_prices;
// states["Lagos"].price_ngn_mt, states["Kano"].price_ngn_mt
```

### Price drivers panel
```javascript
const res  = await fetch('https://pis-api.agrolinking.com/drivers/Rice%20(local)');
const data = await res.json();
// one card per factor (weather, season, fuel, exchange rate, inflation, world price); /factors is deprecated
```

### Price alert creation
```javascript
const res = await fetch(
  'https://pis-api.agrolinking.com/alerts/saved' +
  '?commodity=Rice%20(local)&threshold_price=1500000&direction=above',
  { method: 'POST', headers: { Authorization: `Bearer ${googleIdToken}` } }
);
const alert = await res.json();
// alert.alert.id (a number) — save this to check or delete later
```

---

## Data Update Schedule

| Update | Frequency | Method |
|---|---|---|
| Prices, forecasts, zonal prices, intelligence, checks | Daily, about 05:30 Lagos (back-up runs at 07:43, 09:23 and 11:37 if the first one didn't happen) | GitHub Actions `daily_pipeline.yml` |
| Fair accuracy test | Mondays, in the daily run | `scripts/research/forecast_audit.py` |
| Monthly accuracy report | First run of each month | `pipeline/18_accuracy_report.py` |
| Web price search | Twice a day (03:11 and 15:11 Lagos) plus once in the daily run | `web_price_stream.yml`, `pipeline/10_web_price_search.py` |
| Uptime check (API, website) | Every 3 hours | `web_price_stream.yml`, `pipeline/uptime_check.py` |
| Agricome prices | When pasted from Agricome's posts | Manual: append to `data/raw/agricome_raw.csv` |

---

## Deployment Notes

The API is deployed on a VPS, served at `pis-api.agrolinking.com`. It autodeploys on every push to the `main` branch of `Agrolinking-Solutions/Agrolinking-Intelligence` — same workflow as Render before it.

The `as_of` field on every endpoint shows the date of the last pipeline run. If it shows a date older than today, the pipeline may not have run — check GitHub Actions logs.

