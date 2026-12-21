# Agrolinking Commodity Intelligence Platform

Daily wholesale price intelligence and forecasts for Nigerian agricultural commodities, built by Agrolinking Solutions.

![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![License](https://img.shields.io/badge/License-Proprietary-red)
![Status](https://img.shields.io/badge/Status-Production-green)

- **Web app:** [pis.agrolinking.com](https://pis.agrolinking.com) (frontend lives in a separate repository)
- **API:** [pis-api.agrolinking.com](https://pis-api.agrolinking.com) · interactive docs at [/docs](https://pis-api.agrolinking.com/docs)
- **Pipeline:** GitHub Actions, every morning, plus a web price search twice a day and an uptime check every 3 hours

---

## What it does

- **Prices for 18 commodities.** Hibiscus, Sesame, Ginger, Cocoa, Soybeans, Cashew Nuts, Sorghum, Beans (white), Beans (red), Maize (white), Maize (yellow), Wheat, Rice (local), Rice (foreign), Meat (beef), Meat (goat), Fish (dried) and Eggs. The legacy "Rice" series, built on World Bank estimates, was retired on 23 October 2026 once the website showed the two rice types.
- **One price basis: wholesale.** Every price is wholesale, in naira per tonne. Eggs are per crate of 30. Meat, fish and eggs are shop (retail) prices until a wholesale source exists, and they are labelled that way.
- **Real data first.** Each price point records its source. Real observed prices (partner, exchange, market-monitor and vetted web prices) are kept apart from estimates (interpolated, synthetic, World Bank model, platform model), and the API labels every point.
- **Forecasts for 6 horizons:** next day, 1 week, 2 weeks, 1 month, 3 months and 6 months, each with a range.
- **A forecast method chosen daily by measured accuracy.** For each commodity, the method that is most accurate on real past prices is used. Accuracy is measured, published at `/accuracy`, and tracked against the prices that actually arrive.
- **State prices** for 12 states in 6 zones. Each state price is labelled as using a measured or an estimated state price gap.
- **Daily data checks.** Every morning the run checks freshness, compares our prices with independent web and exchange prices, applies a quality gate, and posts a plain-language status at the top of the GitHub run page.

---

## Data sources

| Source | What it gives | How often | Used as |
|---|---|---|---|
| **Agricome Africa** | Wholesale prices for hibiscus, sesame, ginger, cocoa, soybeans, cashew and sorghum | Weekly, pasted from their Threads posts into `data/raw/agricome_raw.csv` | Real, highest priority |
| **WFP Nigeria** (HDX) | Monthly shop prices from about 24 North-East markets (Borno, Yobe, Adamawa) for beans, rice, meat, fish, eggs and sorghum | Monthly, about 4 weeks late (step 00d) | Real. Beans, sorghum and rice are converted to wholesale-equivalent using measured wholesale/retail ratios |
| **FEWS NET** (via FAO's price API) | Weekly wholesale prices for Kano (Dawanau), Ibadan, Kaura Namoda and Maiduguri | Weekly, about 7 weeks late (step 00f) | Real for White maize and Rice (foreign). Comparison only for the others |
| **FEWS NET data API** (fdw.fews.net, public) | Monthly wholesale prices for 9 markets (Kano Dawanau, Ibadan Bodija, Maiduguri, Biu, Damaturu, Potiskum, Mubi, Kaura Namoda, Dandume): cowpeas, milled and imported rice, sorghum, maize | Monthly, about 3 weeks after the month (step 00m) | Real, from 21 Dec 2026: carries both beans and both rices on from WFP's latest month, and fills sorghum weeks Agricome has no post for - always on the lead source's level (see "Gap filling" below) |
| **AFEX exchange** (via Mansa Markets) | Daily exchange prices: maize, sorghum, soybean, rice (paddy), cocoa, ginger, cashew, sesame | Daily (step 00e) | Real for White maize (Mansa Markets confirmed the grade, 3 Nov 2026) and, from 21 Dec 2026, for Sorghum weeks Agricome hasn't posted (on Agricome's level). Comparison only for the others |
| **Web price search** (Claude API with web search) | Named, dated prices found online | Twice a day, plus a daily sweep | Real only after vetting (step 00c), and only for commodities with no fresh partner price. Wholesale or exchange prices; for beef, goat, dried fish and eggs (priced as shop prices) retail prices |
| **Agrolinking field collection** | Wheat, across 10 states | Stopped 13 April 2026 | Real |
| **ColdHubs Market Weekly** | Bag prices by zone from ColdHubs' hub managers: tomatoes (50 kg), pepper (25 kg) | Weekly (step 00i) | Farm crop prices only (see below) |
| **Business A.M.** | A weekly wholesale list with bag sizes: tomatoes, onions, tatashe/rodo/shombo pepper, sweet potatoes. Market not named | Weekly (step 00i) | Farm crop prices only |
| **Eurostat Comext** (DS-045409) | The EU's imports from Nigeria by product: value and weight, so a price per tonne landed at the EU border. Sesame, cocoa, cashew kernels, ginger, soybeans | Monthly, about 10 weeks late (step 00k) | Export prices only (see below) |
| **West African markets** (via FAO's price API) | Niger, Cameroon, Benin, Togo and Chad: their statistics offices, FEWS NET and Afrique Verte. Maize, sorghum, cowpeas, imported rice | Monthly, 1-3 months late (step 00k) | Export prices only |

**Supporting data, all real:** inflation and the official US$ rate from the **Central Bank of Nigeria** (step 00g), petrol prices from WFP, NOAA's El Niño index, world benchmark prices for maize, wheat, rice, soybeans and cocoa (Mansa Markets, step 00e), and weather (NASA POWER history, refreshed daily for the last 45 days, plus MET Norway's ~9-day forecast for 23 places, step 00). After the latest real figure each series is carried forward flat, never projected. Until October 2026 these files ran on as smooth projections.

**Estimates, always labelled:** World Bank Real-Time Prices model rows, prices interpolated between two real prices, synthetic rows rebuilt from international prices × FX, and the platform's own daily model price.

The list of sources that count as real lives in one place: `PARTNER_SOURCES` and `REAL_SOURCES` in `config/settings.py`.

**Gap filling (from 21 Dec 2026).** Each commodity has a lead source (Agricome for sorghum, WFP for the beans and rices). Another source fills only the weeks the lead has no price for, and is first put on the lead's level: multiplied by the median of the lead's monthly average over that source's, across the last 6 months both have (`LEVEL_MATCH` in `pipeline/01_ingest.py`; the row's notes give the factor). With fewer than 3 shared months it is used as it is and says so. Raw WFP sorghum ran 6-25% above Agricome in 2026, so its fills put zigzags in the line (Apr-Aug 2026). Sorghum gaps are filled by AFEX first (daily), then WFP, then FEWS NET; the beans and rices are carried on by FEWS NET's monthly figure only after WFP's latest month.

---

## Daily pipeline

`.github/workflows/daily_pipeline.yml` runs at **04:17 UTC (05:17 Lagos)**. Backup slots at **06:43, 08:23 and 10:37 UTC** run only if the day's run hasn't committed. GitHub drops scheduled jobs at busy times, so a gate job checks for today's commit before doing anything. The run can also be started by hand from the Actions tab.

| Step | Script | What it does |
|---|---|---|
| 00 | `11_external_factors.py` | Live FX and weather (NASA POWER history; MET Norway forecast for 23 places) |
| 00h | `weather_report.py` | Today's weather report and a 7-day weather card per commodity, served at `/weather/today` and `/weather/{commodity}` |
| 00b | `10_web_price_search.py` | Daily web price sweep, saved to Postgres `web_price_estimates` |
| 00c | `14_promote_web_prices.py` | Vets web prices; accepted ones go to `data/raw/web_prices.csv` |
| 00d | `refresh_wfp_hdx.py` | Downloads and validates the latest WFP file |
| 00e | `fetch_afex_prices.py` | AFEX exchange prices to `data/raw/afex_prices.csv` |
| 00f | `fetch_fao_prices.py` | FEWS NET wholesale and NBS retail prices to `data/raw/fao_fpma_prices.csv` |
| 00m | `fetch_fews_prices.py` | FEWS NET's monthly wholesale prices by market, from its own data API, to `data/raw/fews_prices.csv` |
| 00g | `fetch_macro.py` | CBN inflation and exchange rate, WFP petrol: rebuilds `inflation.csv`, `fx_rates.csv` and `fuel_prices.csv` |
| 00l | `fetch_nbs_cpi_groups.py` | NBS price groups, monthly and national (CPI report Table 2): farm produce, imported food, energy (diesel, kerosene, gas, electricity), transport, food. Into `nbs_cpi_groups.csv`; downloads only when a new month is on the NBS microdata catalog. NBS's separate diesel, petrol, food and transport-fare price watches stopped at May 2026 |
| 00i | `fetch_produce_prices.py` | ColdHubs and Business A.M. fresh-produce prices to `data/raw/produce_prices.csv` |
| 00j | `farm_prices.py` | ₦/kg for the AgLens farm crops, served at `/farm-prices` |
| 00k | `fetch_export_prices.py` | EU import prices (Eurostat) and West African market prices (FAO) to `data/raw/export_prices.csv` |
| 01 | `01_ingest.py` | Merges all sources into `data/processed/agrolinking_master.csv`, ranked by source priority |
| 02 | `02_clean.py` | Fills gaps between real prices (labelled), drops outdated estimates; never edits real prices |
| 03 | `03_features.py` | Per-commodity feature tables |
| 04 | `04_train.py` | Trains the ML ensemble for comparison; local only, not in the daily run since 10 Nov 2026 |
| 04b | `13_select_forecaster.py` | Backtests every forecast method on real prices and picks each commodity's method |
| 05 | `05_forecast.py` | Forecasts 6 horizons with ranges |
| 06 | `06_validate.py` | Checks forecasts against the latest real price (corrects only the old ML ensemble); writes CSV and Postgres |
| 06b | `15_track_accuracy.py` | Scores past published forecasts against the real prices that arrived |
| 07 | `07_zonal_forecast.py` | State and zone prices |
| 08 | `08_intelligence.py` | Food price index, movers, early warnings, arbitrage, confidence |
| 08a | `20_export_prices.py` | Prices abroad vs today's prices, and each zone state's cost to get a commodity to the port or border, served at `/export-prices` |
| 08b | `price_drivers.py` | Price-driver cards per commodity (weather, season, climate, fuel, exchange rate, inflation, world price), served at `/drivers` |
| 08c | `21_daily_content.py` | One ~60-75 second video script a day on one commodity picked at random (each comes up once every 18 days): the story, in simple English, of why its price is rising or falling. Reasons: the rule our own forecast follows (what makes the daily moves), recent real prices, the crop calendar (harvest, lean season, Christmas), fuel / naira / food inflation from-to, NBS price groups, export prices, AFEX exchange prices (weekly averages), season, weather, world price (`outputs/content/`). One Claude call a day; any number not in the fact sheet rejects the draft and a fixed template is used. Script only |
| 09 | `09_staleness_check.py` | Flags commodities without a recent real price |
| 09b | `16_cross_check.py` | Our prices vs AFEX and web wholesale prices (agree / check / disagree) |
| 09c | `17_price_alerts.py` | Opens a GitHub issue (label `price-alert`) for each commodity whose sources disagree; closes it when they agree again |
| 09e | `19_feed_alerts.py` | Opens a GitHub issue (label `data-feed`) when Agricome, AFEX or the fresh-produce reports stop; closes it when they resume |
| 09g | `db_security_check.py` | Read-only report of what the pipeline's Postgres login can do |
| 09f | `18_accuracy_report.py` | First run of each month: last month's forecasts vs real prices, as a GitHub issue (label `accuracy-report`) |
| 09d | `data_checks.py` | Daily accuracy checks for every commodity, served at `/checks` |
| | `tests/` (pytest) | Rule and data tests; a failure shows on the run page without stopping publication |
| | `data_status.py` | Plain-language real-data status at the top of the run page |
| | `quality_gate.py` | Blocks publishing if outputs contain NaN, conflict markers or missing commodities, a broken 6-month curve or range, or the newest output files come from different runs |
| | (commit) | Commits data and outputs to `main` |

**Other workflows:**
- `web_price_stream.yml`: twice a day (02:11 and 14:11 UTC; every 3 hours until 17 Nov 2026), a focused web search for commodities without a fresh partner price, plus two others in turn, rotating through exchange, official, northern-market, southern-market and news sources. Every 3 hours (at :41) it also runs the uptime check.
- `probe_ncx.yml` (removed 17 Nov 2026): logged NCX's public price ticker daily from 29 Sep. All 14 prices stayed the same on all 48 reads, so NCX is not a price source. The log stays in `data/research/ncx_probe_log.csv`.

---

## Forecasting

- **Published line: recent trend + the usual seasonal rises and falls (14 Dec 2026).** A flat line gives no decision, so every forecast follows the recent real-price trend for up to 3 months plus half of the commodity's usual seasonal pattern (`drift_models.py` `SHAPE_METHODS`, `config/settings.py` `PUBLISHED_METHOD`); shop prices (beef, goat, eggs, dried fish) follow half of food inflation plus their seasonal pattern (`MOVING_METHODS`). The pattern is a smooth curve learned from the commodity's own real prices (3+ years), else the EU's import prices from Nigeria (Eurostat, months with 10+ tonnes), else the crop calendar (an estimate, labelled; hibiscus and soybeans); wheat has none and follows its trend only. Fair test since 2016 (16 commodities): 1 week 91.7%, 1 month 89.2%, 6 months 77.2%, vs 91.4 / 89.0 / 76.6% holding the price. Week-to-week zig-zags are not forecast; the range band shows the usual spread. The API describes each line as rising/falling phases with an expected high and low (`outlook`, `pipeline/outlook.py`), and `/history/{commodity}/candles` gives market-style candles built only from observed prices. 12-14 Dec 2026 every line held the latest real price (audit F3: the old per-commodity method choice lost to that at every horizon); the old rules below still run as the weekly "challenger" and the run note lists a commodity where they beat the published line by 0.5 points at 1 week and 1 month on later prices.
- **Challenger rules (`13_select_forecaster.py`, `drift_models.py`).** The candidates are: price holds (naive), rise with food inflation, recent trend, a trend/inflation mix, and seasonal patterns (with or without inflation). Each is tested by rolling backtest on real prices at 1, 2, 3 and 6 months ahead. A challenger must beat "price holds" by 0.3 points to win. Methods within 0.3 points of the best overall are a tie, and the one most accurate at 1 month wins it. When "price holds" wins by less than 0.3 points, rising with half of food inflation is used instead, so that equally accurate forecasts don't show a flat line. If "price holds" still wins, any sloped method within 0.3 points of it at 1 week and at 1 month, and at most 3 points worse at 6 months, is used instead (the best-scoring one; John, 10 Nov 2026). The API's `forecast_basis` says in plain words what the published line assumes ("Rises with food inflation" and so on). The trend is measured only on partner prices and the weeks filled in between them; until Nov 2026 its 26-week window reached back into World Bank × FX estimates for about a fifth of the Agricome crops' test forecasts.
- **Every forecast is built from the latest real price** (partner, AFEX, FEWS NET or an accepted web price), exactly as the backtest tests it. When that price is older than this week, the chosen method carries it forward to today (the run date, where every horizon starts: "1 week" is today + 7 days), and the API shows both: `latest_real_price` (price, date, source) and `last_known_price`, with `carried_forward_days` (how far it was carried). `start_is_estimate` is true only when the start is an estimate rather than the commodity's own real price (today yellow maize, from white maize; see `start_from`). Until October 2026 each run started from the previous run's own forecast, so the method's drift compounded once per run (white maize ₦450,000 real crept to ₦454,779 over four runs).
- **Long-range blend.** Some methods win near term and others at 6 months. Where a real pattern (seasonal or trend) beats the champion at 6 months by at least 1 error point, the forecast follows the champion for 3 months and moves to that pattern by month 6. Imported rice, for example, holds near term, then follows its recent trend.
- **Methods are chosen on normal conditions.** The choice uses test forecasts made when the latest real price was at most 12 weeks old, so a data gap (FEWS NET's 2025 pause left white maize 10 months without a real price) doesn't decide the method. Reported accuracy still counts every test forecast.
- **Climate was tested and left out.** Adding this season's rainfall or the El Niño index made 3- and 6-month forecasts less accurate on real prices (6-month error 22.7% → 27.8%; see `scripts/research/climate_signal_backtest.py`). So climate is shown as context on the price-driver cards and is not used in the forecasts.
- **Ranges** come from each commodity's measured error at each horizon, worked out for every day ahead (under a week, the 1-week error scaled by the square root of time).
- **The ML ensemble** (ARIMA, Prophet, XGBoost) is not published (the backtest showed it lost to simpler methods) and hasn't been trained in the daily run since 10 Nov 2026; `pipeline/04_train.py` can be run locally for comparison. `FORECAST_CHAMPION_MODE` defaults to `live`; in live mode a commodity without a champion forecast is left out (the quality gate then stops the run) rather than falling back to the ML ensemble.
- **Accuracy is measured, not assumed.** Accuracy = 100 minus mean absolute % error against real prices, at 1 week and 1 month ahead (the goal is 95% at both). `/accuracy` serves the backtest, the weekly fair test and the live record of published forecasts, each next to "price holds" (today's price, unchanged) - the bar a forecast has to beat.
  - **Test forecasts use only prices that had reached us by then** (`PUBLICATION_LAG_DAYS` in `config/settings.py`): WFP arrives about 4 weeks after its date, FEWS NET about 6, Agricome about 2 (pasted by hand), AFEX within days. Assuming instant data had put the 1-month figure about 3 points too high.
  - **A WFP month still filling in is provisional.** WFP publishes a month while markets are still reporting (9 Nov 2026: November with 14 of ~19). A recent month with under 85% of its usual markets keeps its own average - in past file versions such months later moved by 1.3% on average, up to 5.6% - but is labelled `WFP_provisional`: forecasts start from it, none is scored against it until WFP completes it.
  - **Commodities with no real price in 12 weeks are left out** of the averages (today Wheat and Yellow maize): a forecast from a price older than that is about 34% accurate.
  - **10 Nov 2026**, last two years (daily selection): 1 week 91.2% (3 of 16 at 95%), 1 month 88.4% (2 of 16). Fair replay since 2016 (`scripts/research/forecast_audit.py`, method chosen only from results known then): 1 week 91.3% (3 of 16), 1 month 88.8% (1 of 16). In both, the forecasts score about the same as "price holds": what holds accuracy back today is how late and how sparse the real prices are, more than the method.
  - **Live record** (`15_track_accuracy.py`): a published forecast is checked only against a real price dated after the day it was made, and each figure gives the number of distinct real prices it rests on (`real_prices`). Forecasts made on consecutive days share their real price, so the number of forecasts overstates the evidence.
  - Earlier figures - 92.8% (Oct 2026), 92.7% (Nov) - counted wheat on a 7-month-old price and assumed instant data; filled-in starting prices had flattered them further before October (white beans 87.4% vs 80.2%).
- **Forecast ranges aim to hold the real price 80% of the time** (`drift_models.range_halfwidth`, calibrated by the fair replay: 82 / 82 / 83 / 81 / 78% at 1 week to 6 months, Nov 2026). A range starts from the error measured at that horizon - on fresh-data test forecasts when today's latest real price is under 4 weeks old (the typical fresh-data error if a commodity has no fresh-data record yet, e.g. White maize, whose FEWS NET prices were always 6+ weeks late) - widens when the latest real price is older, never narrows further out, and is capped at ±80%. A commodity with no measured accuracy uses the typical error across commodities. Published 1-week ranges held only 39% of the time until Nov 2026, when their error was still measured as if prices arrived instantly and the 1-week error was guessed.

## Validation and data quality

- **Reference price:** the latest real price no more than 45 days old, the newest by date, which is the same price the forecast is built from. The hand-typed `MANUAL_PRICES` in `06_validate.py` are only a last-resort fallback. Forecasts from the chosen method are checked against the reference, not corrected toward it: correcting would only re-apply the same price, or a stale hand-typed one, and undo the tested move since then. The older ML ensemble is still corrected as before.
- **Web prices** are promoted only when all of these hold: medium or high confidence; a wholesale or exchange price; a named URL; a dated source no more than 21 days old; newer than our latest price; within a sanity band; and a second website agrees when the move is over 15%. When a commodity has no recent partner price, the band is centred on our last accepted web price or a sibling commodity (yellow maize = white maize × 1.023), never a World Bank estimate.
- **Human review lists:**
  - `data/raw/web_prices_withdrawn.csv` removes a specific bad web price.
  - `data/raw/web_sources_blocked.csv` blocks a whole website.
  - `data/raw/web_sources_levels.csv` sets the price level for pages the search misreads. Nairametrics' monthly Lagos food-price survey is a shop price: it was read as wholesale and opened maize alerts #7 and #9 at 2 to 2.6 times the wholesale price. Its prices are listed, not compared or used.
- **Cross-check:** the daily `/crosscheck` report flags commodities where independent prices disagree with ours by more than 30%. AFEX ginger is a different grade (fresh, not dried split), so it is listed but not compared. The AFEX price used is the middle of its last 5 trading days, because single days swing (soybean ₦598K → ₦645K → ₦549K in three days).
- **AFEX comes only through its own reader.** `fetch_afex_prices.py` knows each commodity's grade, so the web search skips Mansa Markets, and web copies of its prices are never promoted or cross-checked (`READ_DIRECTLY` in `config/settings.py`). AFEX maize is white maize (Mansa Markets, 3 Nov 2026) and counts for White maize; from 15 Oct to 5 Nov 2026, while the grade was unknown, it was used for Yellow maize.
- **Yellow maize has no real price of its own since January 2023.** It is shown as white maize's real price × 1.023 (yellow's measured premium: WFP, same market and month, 2014–2023, 1,320 market-months), labelled an estimate on the charts and in `start_from`, and its accuracy is not reported (`13_select_forecaster.py` and the fair audit report none for a commodity with no real price in the last 12 weeks; today that is Yellow maize and Wheat).
- **Price alerts (step 09c):** each disagreement opens one GitHub issue labelled `price-alert`, which emails everyone watching the repository. The issue text updates daily. It emails again only if the gap moves by 10 points or more, and closes itself once the gap is under 25%, or after 7 days with no current independent price to compare. Click **Watch** on the repository to receive them.
- **Daily accuracy checks (step 09d, `/checks`):** for every commodity, ok / check / problem on: unit errors (latest real price 2x or more from its recent median), one-off spikes that reverse, real sources that disagree by 25%+, shop prices mixed into a wholesale series, data age, share of filled-in weeks, whether the forecast starts from the price we held, forecast sanity (positive, inside its range, 1-month move within 3x the measured error), tested accuracy against the 95% goal, live accuracy, and the cross-check. The table is shown on each run page.
- **Tests (`tests/`):** rule tests (ranges, method choice, cross-check, alerts, ingest) and data tests that fail if a known error comes back (CFA-franc border prices, the duplicated WFP extract, future-dated or non-positive real prices). They run in every daily pipeline.
- **History fixes (October 2026):** WFP's cross-border markets reported in CFA francs until 2016, although the file labels them Naira, which inflated pre-2016 white maize and sorghum about 2x and imported rice by 61%; they are now dropped before 2017. An older WFP extract stored in the Agricome file duplicated about 99% of the current WFP/FEWS NET months, a week apart; only the months the current data lacks are kept, scaled to its level and labelled WFP.

## Weather

- **Daily weather report and commodity cards** (`weather_report.py`, `/weather/today`, `/weather/{commodity}`): every morning, today and the next 6 days for 23 places (the capitals of the main growing states and each zone's main city). Each day has a condition in plain words, an icon symbol, high and low, rain, wind and humidity. Each commodity card covers its main producing states (`GROWING_STATES`), with a combined 7-day strip, each state's days, a one-line outlook ("Dry week ahead", "Heavy rain on Tue in Cross River") and a one-line general guidance for the time of year (`CROP_CALENDAR`).
- **Sources, all free for commercial use:** MET Norway's Locationforecast for the forecast (CC BY 4.0; show "Data from MET Norway" wherever it appears; free icons at github.com/metno/weathericons), and NASA POWER for observed history. Open-Meteo was used until October 2026, but its free service is for non-commercial use only. MET Norway gives no chance-of-rain figure for Nigeria, so the cards show expected rainfall instead.
- **Weather is context, not a forecast input.** A backtest found it adds about 0.4 accuracy points, and the guidance lines are general crop-calendar knowledge, not effects measured on prices.

## State prices

State price = national price × that state's price gap (`pipeline/state_factors.py`).
- **Measured gaps** come from FEWS NET weekly wholesale prices for 2023–2026 where FEWS NET has the market (Lagos, Kano, Oyo, Borno, Kaduna). Elsewhere they come from WFP wholesale prices for 2019–2023.
- **Estimated gaps** come from the fixed table `data/external/state_price_differentials.csv` for everything else.
- A measured gap that compares different products is dropped (`EXCLUDE` in `state_factors.py`): Oyo red beans (WFP's Ibadan "brown cowpeas" ran below white cowpeas in the same market; it put Oyo at 880K/t against Lagos 1.38M on /arbitrage, while 2026 market reports put Ibadan at or above Lagos).

Road distances (`pipeline/routes_table.py`, used by /routes and /arbitrage) cover all 66 pairs of the 12 states, from rome2rio's driving distance (checked 21 Dec 2026). Pairs used to be estimated through Kano, so Kaduna-Oyo was 1,055 km against a real 647.

`/zonal/{commodity}` and `/history/{commodity}?state=Lagos` report which kind each price is (`price_basis`).

## Farm crop prices (for AgLens)

AgLens puts a naira value on each farm's harvest. For seven crops it grows that PIS doesn't forecast (cassava, yam, groundnut, tomato, sweet potato, onion and pepper), `farm_prices.py` gives a price per kg in the form the farmer sells. Each price carries its date, source, level and zone. These prices have no forecast and are not on the client dashboard.

- **Sources:**
  - ColdHubs weekly zone prices (tomato, pepper).
  - Business A.M.'s weekly wholesale list (tomato, onion, pepper, sweet potato). Its prices are written as prose, so `fetch_produce_prices.py` reads them with strict patterns. It skips any clause that names two items, any item without a bag size, and any item whose figures disagree within an article. It saves the sentence each price came from.
  - WFP's monthly shop prices for Borno and Yobe (yam, groundnut, tomato, onion). A month is used once 8 markets have reported.
- **Prices go stale:** a price is dropped after 45 days (60 for WFP, which is monthly and published late).
- **Choosing a price for a farm:** first its own zone, then a national wholesale price (no zone named, or the median across zones), then another zone. Wholesale comes before retail, and newer before older, within each step.
- **These are market prices, not farm-gate prices.** No regular source publishes farm-gate prices for these crops.
- **Cassava (fresh roots) has no current source** and stays unpriced.
- **Endpoints:**
  - `/farm-prices` and `/farm-prices/{crop}` take `?state=` to pick the farm's zone. The single-crop endpoint also lists the price in every zone and the other varieties.
  - `/forecasts/{crop}` returns the national price in the shape AgLens already reads, with `price_only: true` and no horizons.

## Export prices

What buyers outside Nigeria pay, and what it costs to get each commodity to them from each of the 12 zone states. Built by `20_export_prices.py` from `data/raw/export_prices.csv`. Settings are in `config/settings.py` (`EU_PRODUCTS`, `WA_PRODUCTS`, `EXPORT_PROHIBITED`, `STATE_MARKETS`).

- **EU price:** declared value over weight of the EU's imports from Nigeria (Eurostat). This is a landed price at the EU border, with sea freight and insurance paid. It is not a price at Lagos port. A month counts only on 10 tonnes or more.
- **West African price:** the market's own price in Niger, Cameroon, Benin, Togo or Chad. Wholesale comes before retail.
- **Conversion to naira:** the latest CBN euro rate, so prices compare with today's. CFA francs convert through the fixed rate of 655.957 per euro.
- **Per state:**
  - **Buy price:** the state's price today, or an Agrolinking field quote from that state in the last 30 days. The state price is measured from market data or estimated where there is none; `buy_price_basis` says which.
  - **Freight:** road freight to the exit point, an estimate. For the EU the exit is the nearer of Lagos and Onne ports; for West Africa it is the market itself.
  - **Cost at exit:** buy price plus freight.
  - **Room:** what is left of the price abroad after the cost at exit. It still has to cover export charges, sea freight or border costs, and margin.
- **Listed, never compared:**
  - What Nigeria prohibits exporting: maize, beans, rice and imported food (Export (Prohibition) Act 1989).
  - Cashew kernels, because our cashew price is for raw nuts.
  - Retail prices abroad.
  - Prices more than 6 months old.
- **Endpoints:**
  - `/export-prices` (`?region=EU` or `West Africa`).
  - `/export-prices/{commodity}` (24 months' history and every state's row; `?state=`).

---

## API

FastAPI, `api.py`. Interactive reference: [pis-api.agrolinking.com/docs](https://pis-api.agrolinking.com/docs).

| Area | Endpoints |
|---|---|
| Status | `GET /`, `/health`, `/meta` (sources, markets and accuracy, counted from the data) |
| Prices and forecasts | `/summary`, `/commodities`, `/forecasts/latest`, `/forecasts/{commodity}`, `/forecasts/{commodity}/{horizon}`, `/prices/kg`, `/prices/kg/{commodity}` |
| History | `/history/{commodity}` (`days`, `resolution`, `state`; each point labelled with its source), `/history/compare`, `/history/fpi` |
| States and trade | `/zonal/latest`, `/zonal/{commodity}`, `/spreads`, `/arbitrage`, `/arbitrage/{commodity}`, `/routes`, `/routes/{origin}/{destination}`, `/supply`, `/supply/{zone}` |
| Intelligence | `/intelligence/latest`, `/index/food`, `/index/volatility`, `/outlook/30d`, `/movers`, `/confidence`, `/alerts/early-warning`, `/shortage-surplus`, `/seasonality/{commodity}`, `/factors` |
| Price drivers | `/drivers` (all commodities), `/drivers/{commodity}` (full cards with sources and dates). The older `/factors` is superseded |
| Weather | `/weather/today` (today and the next 6 days for 23 places, by zone; `?zone=`, `?main_cities_only=true`), `/weather/{commodity}` (7-day card for its main producing states, with an outlook and general guidance) |
| Farm crops (AgLens) | `/farm-prices`, `/farm-prices/{crop}` (₦/kg for cassava, yam, groundnut, tomato, sweet potato, onion and pepper; `?state=`) |
| Export prices | `/export-prices` (EU import prices and West African market prices; `?region=`), `/export-prices/{commodity}` (history and each zone state's cost to the port or border; `?state=`) |
| Data quality | `/accuracy`, `/checks`, `/crosscheck` |
| Alerts | `/alerts/latest` (WhatsApp/email-ready text); `/alerts/saved` (GET, POST), `/alerts/saved/{alert_id}` (DELETE) and `/alerts/check`, which need a Google sign-in token |

**Protections:**
- Requests are rate-limited to 60 a minute per visitor by default.
- Browser access is limited to the Agrolinking domains (`CORS_ALLOWED_ORIGINS`).
- Saved alerts verify the user's Google ID token (`auth.py`).

The API reads the pipeline's output files and, where configured, Postgres/TimescaleDB.

---

## Running it locally

```bash
git clone https://github.com/Agrolinking-Solutions/Agrolinking-Intelligence.git
cd Agrolinking-Intelligence
python -m venv venv
venv\Scripts\Activate.ps1        # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
```

**Core forecasting steps.** These use the data already in the repo and need no keys:

```bash
python pipeline/run_pipeline.py --skip-train   # external factors, ingest, clean, features, method selection, forecast, validate
python pipeline/quality_gate.py
```

**Full run, same order as GitHub.** Steps that need a key or the database skip themselves cleanly when it isn't set:

```bash
python pipeline/11_external_factors.py
python pipeline/10_web_price_search.py          # needs ANTHROPIC_API_KEY + database
python pipeline/14_promote_web_prices.py        # needs database
python pipeline/refresh_wfp_hdx.py
python pipeline/fetch_afex_prices.py
python pipeline/fetch_fao_prices.py
python pipeline/01_ingest.py
python pipeline/02_clean.py
python pipeline/03_features.py
python pipeline/04_train.py                     # optional: ML comparison only, not in the daily run since 10 Nov 2026
python pipeline/13_select_forecaster.py
python pipeline/05_forecast.py
python pipeline/06_validate.py
python pipeline/15_track_accuracy.py
python pipeline/07_zonal_forecast.py
python pipeline/08_intelligence.py
python pipeline/09_staleness_check.py
python pipeline/16_cross_check.py
python pipeline/data_status.py
python pipeline/quality_gate.py
```

**API:** `python api.py`, then open http://localhost:8000/docs.

**Tests:** `pytest tests/ -v`

> **Don't commit local outputs.** GitHub Actions commits the official outputs every morning. Local runs rewrite `outputs/` and the master CSV, which then clash with the automated commit. Discard or move them before `git pull`.

### Environment variables

| Variable | Used by | Needed for |
|---|---|---|
| `TSDB_URL`, `PGPASSWORD` | pipeline, API | Postgres/TimescaleDB writes and reads (GitHub secrets) |
| `ANTHROPIC_API_KEY` (`ANTHROPIC_WORKSPACE_ID` if the key is workspace-scoped) | `10_web_price_search.py` | Web price search |
| `GOOGLE_CLIENT_ID` | `auth.py` | Saved alerts (Google sign-in) |
| `FORECAST_CHAMPION_MODE` | `05_forecast.py` | `live` (default), `shadow` or `off` |
| `STALENESS_ALERT_EMAIL`, `ALERT_EMAIL_FROM`, `SMTP_*` | `09_staleness_check.py` | Optional email alerts |
| `ALLOW_LOCAL_DEV_CORS` | `api.py` | Set to `1` to allow localhost browsers during development |
| `GEMINI_API_KEY` | `generate_commentary.py` | Optional market commentary tool (not in the daily run) |

---

## Routine operations

| Task | How |
|---|---|
| **Add Agricome prices** | Append rows to `data/raw/agricome_raw.csv`: commodity, week_start_date, price (NGN/MT), source `Agricom`, notes. They take effect on the next run. |
| **Add field quotes** | One row per trader quote in `data/raw/field_prices.csv`: date, commodity, market, state, price_ngn, unit (`100kg bag`, `50kg bag`, `25kg bag`, `tonne`, `kg`, or `crate` for eggs), price_level `wholesale`, reported_by, notes. A week's quotes become one national price (their median). Only commodities in `FIELD_QUOTES_LIVE` (`config/settings.py`: wheat, yellow maize) feed the forecasts; the others are on trial, shown beside our price in the run status note and `outputs/logs/field_trial.csv`. A live quote more than 1.5 times above or below our price is held back as a likely unit mix-up (run status note, `outputs/logs/field_live.csv`); if the price is right, write `confirmed` in its notes. |
| **Remove a bad web price** | Add commodity, site and price to `data/raw/web_prices_withdrawn.csv`, and delete the row from `data/raw/web_prices.csv`. |
| **Block an unreliable website** | Add the site and reason to `data/raw/web_sources_blocked.csv`. |
| **Mark a page as shop (retail) prices** | Add the site, a part of its URL, `retail` and the reason to `data/raw/web_sources_levels.csv`. |
| **Use another exchange or market-monitor commodity as a real price** | Add it to `AFEX_AS_REAL` or `FEWS_AS_REAL` in `pipeline/01_ingest.py`, after checking how its level compares with existing real data. |
| **Add a commodity** | Add it to `COMMODITIES` in `config/settings.py` and to its source mappings. New Postgres rows are created automatically. |
| **Rebuild the Food Price Index base** | `python pipeline/build_fpi_base.py` rebuilds `data/external/fpi_base_2025.csv` from real 2025 prices. The base is fixed on purpose, so only rebuild it when the 2025 history itself changes. |
| **Check today's data health** | Open the latest Daily Forecast Pipeline run on GitHub (status summary and accuracy-check table at the top), or call `/checks`, `/crosscheck` and `/accuracy`. Open `price-alert` issues list current source disagreements. |
| **Re-test forecast accuracy from scratch** | `python scripts/research/forecast_audit.py --rebuild` replays every commodity fairly (no filled-in starts, method chosen only from what was known then) and checks the ranges. It writes `outputs/backtest/forecast_audit.json`. |

## Deployment

- **API:** runs on Agrolinking's VPS (moved off Render in September 2026). It redeploys automatically when `main` changes; a deploy takes a few minutes.
- **Database:** PostgreSQL/TimescaleDB. Tables include prices, forecasts, commodities, locations, web_price_estimates, intelligence_metrics, users and alerts. Schema in `scripts/migration/schema.sql`; missing columns are added by the pipeline (`pipeline/pg_commodities.py`).
- **Frontend:** [pis.agrolinking.com](https://pis.agrolinking.com), maintained separately.

## Project structure

```
.github/workflows/   daily_pipeline.yml, web_price_stream.yml
config/settings.py   commodities, paths, price sources, model settings
data/raw/            source files: Agricome, WFP, AFEX, FAO/FEWS NET, web prices and review lists
data/external/       FX, weather, fuel, season calendar, zones, state price gaps
data/processed/      agrolinking_master.csv (every price with its source) and per-commodity features
pipeline/            the steps above, plus helpers (drift_models, freshness, state_factors, pg_commodities)
outputs/             forecasts (raw, validated, zonal), intelligence, alerts, backtest, logs
api.py, auth.py, db.py   API, Google sign-in check, database access
docs/                ARCHITECTURE, API, OPERATIONAL_GUIDE, SECURITY, FIXES_AND_IMPROVEMENTS
scripts/             Postgres migration and research scripts
tests/               smoke tests, accuracy rule tests and data tests
```

## Known gaps (November 2026)

- **Wheat** has no real price since 13 April 2026. The web has nothing current, so trader quotes (`data/raw/field_prices.csv`) are the route.
- **Yellow maize** has no real price since January 2023. It is estimated from white maize (`SIBLING_PRICES`) and labelled as an estimate. Trader quotes feed its forecasts directly, as for wheat.
- **Meat, fish and eggs** are WFP North-East shop prices; there is no wholesale source yet. FarmPaddy's livestock index is being set up (see `docs/SECURITY.md` for its terms).
- **Agricome** prices are pasted by hand. A regular feed has been requested.
- **State gaps** for most cash crops and livestock are still estimates.
- `docs/FIXES_AND_IMPROVEMENTS.md` is a history of past changes and mentions services no longer used. This README describes the current system.

## License

Proprietary. Built by Agrolinking Solutions, Nigeria. Data from Agricome Africa (attributed), WFP (CC-BY), FEWS NET and NBS via FAO FPMA, AFEX via Mansa Markets, and Agrolinking's own collection.

Contact: [agrolinking.com](https://agrolinking.com) · info@agrolinking.com

*Last updated: 15 October 2026*
