[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/somanybaby/predicted-predictions-week-01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/somanybaby/predicted-predictions-week-01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

# predicted.gg — Prediction Markets Week 01 Bot

## Files

- `bot.py` — stdlib-only 24/7 trading bot for `asset_class="prediction"` contracts on `https://api.predicted.gg` using live Polymarket Gamma API pricing.
- `main.py` — copies `PREDICTED.json` next to this script into `/output/PREDICTED.json`.
- `LICENSE` — MIT License.
- `README.md` — strategy, mapping benchmark, risk controls, and usage.

## Price Source & Gamma Mapping

`predicted.gg` open prediction instruments (`GET /v1/instruments?asset_class=prediction&resolution_status=open&limit=100`, cursor-paginated) are Polymarket binary contracts (`venue="POLYMARKET"`, `outcome_side` in `{"yes", "no"}`) and do not include a live price field on the instrument listing.

Live prices are fetched from Polymarket's public Gamma API (`https://gamma-api.polymarket.com`):
- **Mapping method**: Exact `question == name` match first (with ASCII-normalized question text fallback). Discovery fetches the top 500 active Gamma markets ordered by `volumeNum` descending (`limit=100`, 5 pages) and falls back to `/public-search?q=<name>` only for remaining unmapped questions. Matched `name -> gamma_market_id` pairs are cached in `state.json` (`gamma_map`) and refreshed every 30 minutes or whenever new instruments appear.
- **Measured match rate**: Probed across all **100 open prediction instruments** (51 unique questions): **98/100 instruments (98.0%)** and **49/51 unique questions (96.1%)** matched via exact `question == name` with valid live `outcomePrices` (only 2 Over/Under sports corner props did not match).
- **Live quote refresh**: Each ~60s poll cycle refreshes all cached market IDs in batches of 25 via `GET /markets?id=...&limit=100` (~0.18s per batch), parsing `outcomes`, `outcomePrices`, `volumeNum`, `endDate`, `active`, and `closed`.

## Strategy Summary

- **24/7 UTC loop**: Polls every 60s with no trading calendar; daily risk segments reset at `00:00 UTC`.
- **Universe filter**: Open prediction instruments (`asset_class="prediction"`, `resolution_status="open"`, `tradable=True`, `close_only=False`, `status="active"`) whose matched Gamma market is active/unclosed with live price in `[0.25, 0.75]`, `volume >= 5,000`, and `endDate` between 12 hours and 60 days away.
- **Price series & entry signal**: Persists per-symbol Gamma price observations in `state.json` (`price_history`). Once a symbol has at least 3 observations in the last 2 hours, buys the `YES` or `NO` side whose price rose by `>= +0.03` over that observed ~2h window while staying within `[0.25, 0.75]` (mean-reversion / no-chasing guard). Candidates are ranked by strongest positive momentum.
- **Order execution**: Sends `type="limit"`, `time_in_force="gtc"`, `asset_class="prediction"` orders with `limit_price = gamma_price + 0.01` for buys (capped at `0.99`) and `gamma_price - 0.01` for sells (floored at `0.01`), snapped to `price_increment`. Quantities target `$1,000` notional (`1000 / price`), floored to `qty_increment` and respecting `min_qty`. Sell orders omit `position_effect`.
- **Exits**: Sources positions from `GET /v1/positions` filtered to `asset_class == "prediction"` (entry price from `avg_cost`). Sells the full position when `price >= entry + 0.10` (take profit), `price <= entry - 0.08` (stop loss), `endDate < 6h` away (resolution-risk exit), or when the daily loss brake triggers. Falls back to `position.mark_price` if Gamma temporarily misses a held contract.

## Risk Controls

- **Asset isolation**: Strictly operates on `asset_class == "prediction"` only; never touches `BTC-USD` or any non-prediction position or order.
- **Daily UTC governor**: Tracks UTC-day equity return from `equity_start`. Profit lock at `+0.8%` halts new entries for the UTC day; loss brake at `-0.4%` immediately flattens all prediction positions and halts entries for the UTC day. Equity is re-checked right before placing entries.
- **Sizing & concentration caps**: Max 12 open positions (including working GTC buy orders), max 1 position per `event_id` (`YES` and `NO` share the same `event_id`), max `$15,000` total prediction exposure, and a hard per-order check refusing any order whose notional exceeds `25%` of current equity.
- **Order hygiene & fail-closed guards**: Persists monotonic `seq` in `state.json` and tags every order `client_order_id = <TAG_PREFIX>.<seq>`, refusing orders when `TAG_PREFIX` is unset. Deduplicates working GTC buy/sell orders via `GET /v1/orders?status=open`, retries HTTP `429` using `Retry-After`, skips entries if Gamma prices are unavailable, and skips the entire cycle if account, positions, instruments, or open-orders fetches fail.

## Environment Variables

- `CT_API_KEY` — predicted.gg bearer API key
- `TAG_PREFIX` — required client order ID prefix (e.g. `mf1.ab12cd34`)
- `STATE_FILE` — path to persisted JSON state (default: `state.json`)
- `LOG_FILE` — path to log file (default: `bot.log`)
- `DRY` — set to `1` to log/print orders without sending them

## Run

Dry run:
```bash
DRY=1 TAG_PREFIX=mf1.test CT_API_KEY=... python3 bot.py
```

Live run:
```bash
TAG_PREFIX=mf1.yourtag CT_API_KEY=... python3 bot.py
```
