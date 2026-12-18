# BOTKO ENGINE v1.2 – APEX 6.12 RSI with automated DEMO trading (DEMO only)

This build is a development integration package based on Botko Engine v1.0 and the supplied APEX 6.12 (3 RSI zones) source. It is **not approved for live trading**. Automated trading exists for the OKX DEMO account only and is off by default (see *Automated DEMO trading* below).

## Included
- Botko v1.0 OKX EEA DEMO client, account-specific EEA SPOT/USDC allowlist, SQLite store, fill-based accounting and guarded order service.
- HTTP Basic authentication for dashboard and data endpoints.
- New `botko_engine/strategy/apex_612.py` module containing APEX 6.12 RSI calculation and signal logic: TradingView-style Wilder RSI, optional SMA/EMA/RMA smoothing, normal/Heikin-Ashi closes, BUY1/BUY2/BUY3 crossovers, RSI SELL crossunder, confirmed-candle selection, fresh-buy-after-exit state, cooldown and 15m filter for sub-15m timeframes.
- Protected read-only `POST /api/strategy/evaluate` endpoint. It returns a signal preview and explicitly returns `order_submitted=false`.
- Strategy module has no access to the order service and cannot submit orders. `BOTKO_ORDER_EXECUTION_ENABLED` remains `0` by default.

## Important differences / not yet ported
- This remains a **signal-and-risk-management integration build**. Position accounting and protective exit decisions are now connected in read-only/preview mode; automated position scanning, execution of exit decisions, candle-wick lookback, partial-exit recovery and full sell lifecycle are not yet enabled.
- The supplied APEX 6.12 file does not contain a working HMA calculation in the strategy evaluator. HMA is therefore not silently invented or enabled here.
- APEX UI settings persistence, scanner loop, Telegram actions and dashboard are not copied. Botko dashboard remains the Botko dashboard.
- The Botko order service currently supports guarded limit IOC orders; this integration does not translate an APEX BUY/SELL signal into an order.
- `PositionManager` now rebuilds Botko-owned open positions from reconciled BKO/BKS fills (net base quantity and USDC fee-aware remaining cost). `GET /api/positions` exposes the read-only DEMO position list.
- `ExitManager` now evaluates confirmed OKX candles using SL 2.55%, BE activation 0.50% / reserve 0.45%, and trailing activation 0.75% / gap 0.35%. Its peak/candle state is persisted in the existing SQLite strategy-state table. `POST /api/positions/exit-preview` returns a decision only; it never submits a SELL.
- Public candles are read through the configured OKX EEA API client; no private DEMO credentials are sent with market-candle requests. Private account and order calls remain DEMO-signed with `x-simulated-trading: 1`.

## Strategy defaults configured for Botko – APEX 6.12
- RSI length 14.
- BUY1 35, BUY2 40, BUY3 52.
- RSI SELL 70.
- Normal candles; signals evaluated after candle close.
- RSI smoothing enabled: SMA, length 3.
- Fresh BUY required after exit; cooldown 120 seconds.
- The source evaluator applies a 15m RSI filter to BUY signals on 3m/5m/8m/10m timeframes.

These are the configured defaults in the Botko strategy settings. They do not mean that automated trading is enabled.

## Local checks
Run from this directory:

```bash
python -m compileall -q .
python -m unittest discover -s tests -v
```

The original v1.1 build reported 51 automated unit tests passing in its build environment. The updated RSI settings and test changes must be run through the full test suite again before relying on that result.

The Botko dashboard has been deployed to Render and connected to the OKX DEMO account in read-only mode. This does not constitute a real order execution or accounting end-to-end test. No DEMO order has been placed.

## Required next phase before any automated DEMO trading
1. Add parity tests comparing APEX and Botko signals on the same recorded OKX candle fixtures.
2. Complete position lifecycle integration: verify restart recovery, partial exits, and Botko-owned versus external OKX balances.
3. Connect exit decisions to a dedicated SELL execution adapter, with a durable exit intent and no duplicate SELL after an unknown POST outcome.
4. Test partial fills, timeout/unknown POST outcomes, restart recovery, duplicate prevention, fee-in-base and fee-in-quote cases.
5. Validate monthly CSV against actual OKX DEMO history and the intended Blockpit import format.
6. Run a supervised OKX DEMO end-to-end test before considering any further activation.

## Environment
Copy `.env.example` to `.env` and set the DEMO credentials and dashboard credentials. For Render, mount persistent disk and set `BOTKO_DB_PATH=/var/data/botko_engine.sqlite3`. Keep `BOTKO_MODE=DEMO` and `BOTKO_ORDER_EXECUTION_ENABLED=0`.


### Protective exit preview — OHLC safety

The DEMO Exit Manager evaluates each confirmed candle against the protective stop derived from the peak known before that candle. A candle's own high is applied only to the next confirmed candle because OHLC data does not reveal whether the high occurred before or after the low. The endpoint is a decision preview only and never submits a SELL order.


## Automated DEMO trading (v1.2)

`botko_engine/trading/autotrader.py` connects APEX signals to the guarded `OrderService`. It is **off by default** and runs only when all three are true:

1. `BOTKO_ORDER_EXECUTION_ENABLED=1` (Render environment),
2. `BOTKO_AUTO_TRADING_ENABLED=1` (Render environment),
3. the dashboard switch is on (`ZAPNÚŤ AUTO DEMO`, confirmation phrase `BOTKO_DEMO_AUTOTRADING_ON`).

`VYPNÚŤ (KILL SWITCH)` always works and is persisted in SQLite. Removing either environment flag also stops it.

Every 20 s one cycle runs:

1. An order already sent is reconciled first (also after the kill switch). Strategy state changes (`mark_buy` / `mark_sell`) happen only after OKX fills are stored in the ledger.
2. No new order while any order intent is PENDING/UNKNOWN, including manual ones.
3. Exits first, for strategy-owned (`BKS`) positions only: protective exit (SL 2.55 %, BE, TTP) on the last confirmed candle, APEX RSI SELL, and a live hard stop on the best bid between candles (stop computed only from already-confirmed peaks). The full position is sold with a limit IOC at bid − slippage; partial fills are retried; after 10 failed attempts the engine halts.
4. Entries from `BOTKO_AUTO_INSTRUMENTS`: limit IOC at ask + slippage for `BOTKO_AUTO_ORDER_USDC`, through the existing atomic risk reservation. At most one BUY attempt per instrument and signal candle (persisted before POST). Signals older than the candle after the signal candle are ignored.
5. Five failing cycles in a row, an inconsistent strategy ledger, or an exit that cannot be sent (e.g. base balance lower than the Botko position) turn the switch off and record the reason on the dashboard.

Manual (`BKO`) and external holdings are never sold by the auto-trader.

**Entry modes** (`BOTKO_AUTO_ENTRY_MODE`): `A` (default) – one BUY per position cycle, lowest crossed zone (unchanged behaviour). `B` – up to three equal BUYs; entry *n* requires a crossover of zone *n* (BUY1 → BUY2 → BUY3) and is allowed only after entry *n−1* has a reconciled fill; the counter resets only after the position is fully closed.

### Order safety changes in v1.2
- Order POSTs carry the OKX `expTime` header (15 s), so a delayed request cannot execute late.
- An explicit OKX application error on POST marks the intent `REJECTED` (it was not accepted) instead of `UNKNOWN`.
- An intent without `ordId` that OKX reports as non-existent (51603) is closed as `REJECTED/NOT_FOUND` only after 120 s. Previously such an intent blocked all orders forever.
- Positions worth less than `BOTKO_DUST_USDC` do not occupy an open-position slot (they still count in exposure).
- An APEX signal that did not become a filled order no longer consumes the post-exit fresh-BUY gate; the gate is consumed in `mark_buy()`.
- Hour timeframes are sent to OKX as `1H/2H/4H` (OKX bar names are case-sensitive).

### Before relying on it
Run it on the DEMO account under supervision first: start with one instrument and a small `BOTKO_AUTO_ORDER_USDC`, check fills, fees, `/api/positions`, the tax CSV, and restart recovery (redeploy while a position is open).

## Strategy settings from the dashboard (v1.4)

The **NASTAVENIA STRATÉGIE** panel edits the auto-trader without a redeploy:
traded pairs, timeframe, order size, slippage, entry mode A/B, the three APEX
RSI BUY zones, the RSI SELL level, stop-loss, break-even and trailing stop,
plus advanced RSI options.

- `GET /api/strategy/profile` / `PUT /api/strategy/profile` (dashboard auth).
- Values are validated with safe bounds (zones must increase, SELL above the
  highest zone, TTP gap below TTP start, BE reserve ≤ BE start, SPOT/USDC pairs
  allowed for the account only).
- Changes are applied between bot cycles (under the cycle lock) and then stored
  in SQLite (`engine_settings`: `strategy_profile_v1`, last 20 changes in
  `strategy_profile_history_v1`).
- Timeframe and entry mode are locked while a strategy (BKS) position or order
  is open.
- Defaults = APEX 6.12 values + `BOTKO_AUTO_*` env; "ŠTANDARDNÉ NASTAVENIA"
  removes the saved profile and returns to them.

### Strategies (each with its own rules and settings)

`strategy` selects the one strategy the bot trades with (`BOTKO_AUTO_STRATEGY`
sets the default). Switching is locked while a BKS position or order is open.

| Key | Buy | Sell / protection |
|---|---|---|
| `APEX_RSI` | RSI crosses a BUY zone from below; optional **HMA filter** (default on, length 24): buys only while the HMA is rising | RSI SELL cross, stop-loss, BE, trailing TP |
| `VOLUME_FIB` | Volume oscillator + Fibonacci modes | stop-loss, trailing, BE, trailing TP, HA exit, Fib stop |
| `PSAR` | Parabolic SAR turns blue (close ≥ SAR); optional T3 Fast > Slow filter | SAR turns red, % stop-loss, optional ATR stop / take-profit (live) |
| `HMA` | HMA turns rising | HMA turns falling, % stop-loss |

All signals use closed candles only; stops use the real OKX entry price. SPOT
only: the SAR script's short side is never traded. Indicator ports live in
`botko_engine/strategy/indicators.py` (ta.wma, ta.hma, ta.rma, ta.atr, ta.sar,
T3).
