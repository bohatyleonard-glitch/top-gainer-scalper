# BOTKO ENGINE v1.1 – APEX 6.12 RSI signal integration (DEMO only)

This build is a development integration package based on Botko Engine v1.0 and the supplied APEX 6.12 (3 RSI zones) source. It is **not approved for live trading or unattended automated trading**.

## Included
- Botko v1.0 OKX EEA DEMO client, account-specific EEA SPOT/USDC allowlist, SQLite store, fill-based accounting and guarded order service.
- HTTP Basic authentication for dashboard and data endpoints.
- New `botko_engine/strategy/apex_612.py` module containing APEX 6.12 RSI calculation and signal logic: TradingView-style Wilder RSI, optional SMA/EMA/RMA smoothing, normal/Heikin-Ashi closes, BUY1/BUY2/BUY3 crossovers, RSI SELL crossunder, confirmed-candle selection, fresh-buy-after-exit state, cooldown and 15m filter for sub-15m timeframes.
- Protected read-only `POST /api/strategy/evaluate` endpoint. It returns a signal preview and explicitly returns `order_submitted=false`.
- Strategy module has no access to the order service and cannot submit orders. `BOTKO_ORDER_EXECUTION_ENABLED` remains `0` by default.

## Important differences / not yet ported
- The strategy-to-order execution coordinator is now wired behind explicit DEMO-only gates. It requires a confirmed candle, a fresh OKX ask/bid, the account-specific SPOT/USDC allowlist, portfolio exposure checks, max open-position limits, lot/min-notional validation, fee reserves and durable signal IDs. BUY sizing uses the conservative initial stop distance and risk budget; RSI SELLs become persisted pending exits and use bounded IOC retries.
- Protective settings default to SL 2.55%, BE activation 0.50% / reserve 0.45%, TTP lock 0.75% / gap 0.35%. The optional candle-wick SL matches APEX: disabled by default, configurable lookback 1–3 candles (default 2), with percentage-SL fallback if confirmed wick history is unavailable.
- The autonomous cycle is **not approved or enabled**. `BOTKO_AUTO_TRADING_ENABLED`, `BOTKO_ORDER_EXECUTION_ENABLED` and `BOTKO_PROTECTIVE_EXIT_ENABLED` must all be explicitly `1` before the loop can submit orders; all default to `0`. No such flags have been enabled by this work. A confirmed BUY fill also creates its initial persisted protective stop before candle replay continues.
- The original APEX 6.12 source contains an optional HMA 65 rising-slope BUY filter. Botko now includes the same optional HMA trend filter (configurable period 2–200); it remains disabled by default, matching the original source default.
- A read-only TOP 20 liquidity scanner follows APEX's 24h quote-volume ranking and 500,000 USDC/day minimum, its excluded-symbol list and initial-symbol fallback. Every result is additionally filtered against the connected OKX EEA account's live SPOT/USDC allowlist, fresh ticker timestamps and a configurable 1% default bid-ask spread cap. The list is shown in the dashboard and never places orders.
- APEX visual dashboard and Telegram actions are not copied. Botko has its own dashboard with persistent RSI, exit-protection and portfolio-risk settings.
- The Botko order service supports guarded limit IOC orders. The new execution coordinator can translate confirmed APEX signals into bounded DEMO IOC intents, but it remains disabled pending supervised end-to-end verification.
- Public candles are read through the configured OKX EEA API client; no private DEMO credentials are sent with market-candle requests. Private account and order calls remain DEMO-signed with `x-simulated-trading: 1`.

## Dashboard configuration
The authenticated Botko dashboard exposes and persists three independent groups in SQLite:
- APEX RSI signal settings.
- Exit protection settings (SL, optional candle-wick SL, BE and TTP).
- Portfolio risk settings (per-order selector, per-position cap, configurable total USDC capital, 1–10 parallel positions, risk percentage and reserve).

The dashboard lets the operator select a per-order cap of 500, 1,000, 2,000, 3,000 or 5,000 USDC, choose 1–10 simultaneous positions, and enter a total Botko exposure budget from 1 to 100,000 USDC. The per-position cap remains a separate limit. Existing installations retain the legacy 100 USDC order setting until the operator changes it. The effective BUY size is always bounded by the order cap, remaining position cap, remaining portfolio budget, risk-per-trade calculation and actual spendable USDC on the OKX DEMO account.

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

The latest verified GitHub Actions run on the development branch passed **296 automated unit tests** on the current portfolio clock-fix branch. This verifies unit-level behavior only; it is not evidence of strategy profitability or a successful exchange end-to-end trade. This verifies unit-level behavior only; it is not evidence of strategy profitability or a successful exchange end-to-end trade.

Do not deploy this development branch to Render yet. CI tests do not constitute a live OKX DEMO integration test. No DEMO order has been placed by this development work.

Current market candles, ticker prices and the TOP 20 scanner come from OKX EEA public market data. A TradingView-specific feed adapter is **not** connected yet; do not assume the bot is reading TradingView's feed.

## Historical backtest (read-only)
The new `ApexBacktest` replays one account-enabled SPOT/USDC instrument using confirmed 15m candles. It evaluates APEX signals at candle close and never fills an entry/RSI exit earlier than the next candle open. Existing protective stops are checked against the candle low before that candle's high can move the stop, avoiding an unsupported intrabar high-before-low assumption. The simulation includes configurable quote-fee and adverse-slippage assumptions and rejects incomplete, gapped or unconfirmed history.

Run with OKX EEA DEMO credentials configured (the script reads historical candles only and never submits orders):

```bash
python scripts/backtest_apex.py --instrument SOL-USDC --since 2026-10-01
```

Optional inputs: `--until`, `--balance`, `--order-size`, `--fee-per-side` and `--slippage-per-side`. Defaults are 1,000 USDC simulated balance, 100 USDC per entry, 0.1% fee per side and 0.05% adverse slippage per side.

The synchronized multi-instrument simulator `ApexPortfolioBacktest` shares one USDC cash balance across all selected instruments. It applies the configured order cap, per-instrument cap, total portfolio exposure, 1–10 concurrent-position limit, risk-per-trade percentage and USDC reserve. It requires the same complete, confirmed 15m timestamps for every pair, uses the account-enabled EEA SPOT/USDC allowlist, loads each pair's OKX lot/minimum-size rules, and executes confirmed signals no earlier than the next candle open. Simultaneous BUY signals use the caller's instrument order as the deterministic priority (pass the scanner-ranked order).

Run it with a comma-separated list of pairs:
```bash
python scripts/backtest_portfolio.py --top 20 --since 2026-10-01
```

By default, the portfolio CLI takes the current scanner-ranked TOP 20 from the account-enabled EEA SPOT/USDC universe. Use `--instruments SOL-USDC,SUI-USDC` to provide an explicit universe instead. The portfolio CLI uses saved dashboard risk/strategy/exit settings when available. It accepts overrides such as `--balance`, `--max-order`, `--max-position`, `--max-exposure`, `--max-open-positions`, `--risk-per-trade`, `--usdc-reserve`, `--fee-per-side` and `--slippage-per-side`. It reads historical candles and instrument rules only; it never submits orders. Both backtest modes are historical simulations, not proof or guarantees of future profitability. Results must be checked across multiple market regimes and fee/slippage assumptions before drawing conclusions.


### Run the portfolio backtest through GitHub Actions (no local Python or Render Shell)
A read-only workflow definition is prepared in this development branch. It has a branch-only trigger on `backtest-trigger.json`, so a later run can be started without merging to `main`: after the OKX **DEMO** credentials are safely stored as repository Actions secrets, create or update that one trigger file and commit it to `botko/apex-rsi-audit`. Do not create the trigger file before the secrets are configured, or the workflow will stop at its credential check. The three required secret names are `OKX_API_KEY`, `OKX_SECRET` and `OKX_PASSPHRASE`. Never put credentials in workflow inputs, source files, commits or chat. The workflow pins `BOTKO_MODE=DEMO` and the official EEA host, calls only account/public GET endpoints through the backtest CLI, and has no order-submission step. It writes the report as a downloadable workflow artifact. The trigger file supplies explicit run inputs and the script uses fresh default APEX/exit settings; it cannot read the private SQLite settings stored on the Render disk. Compare the inputs with the intended dashboard settings before running. No Render deployment is involved. The optional `workflow_dispatch` button will only be available after an approved merge to the default branch; it is not needed for the branch-only trigger.

## Required next phase before any automated DEMO trading
1. Run APEX/Botko parity on recorded OKX candle fixtures and execute the single-pair and portfolio backtests across multiple market regimes. Compare fee assumptions with the actual OKX account fee schedule and test realistic slippage. No profitability claim is justified until those checks are complete.
2. Run a supervised OKX EEA DEMO integration test covering account allowlist, IOC acknowledgements, partial fills, zero fills, timeout/unknown POST, and restart recovery.
3. Verify that every BUY/SELL fill, fee currency, net base quantity, `ordId`, `clOrdId` and `tradeId` is reflected correctly in SQLite and the exported CSV.
4. Validate monthly tax CSV against real OKX DEMO exports and the intended Blockpit import format.
5. Exercise the persisted exit retry ceiling (five attempts with a 15-second minimum interval), unresolved-order lockout, stale ticker handling and recovery after a long outage.
6. Only after these checks, consider supervised DEMO activation. Do not enable unattended trading or LIVE from this development branch.

## Environment
Copy `.env.example` to `.env` and set DEMO credentials and dashboard credentials. Keep `BOTKO_MODE=DEMO`, `BOTKO_AUTO_TRADING_ENABLED=0`, `BOTKO_ORDER_EXECUTION_ENABLED=0` and `BOTKO_PROTECTIVE_EXIT_ENABLED=0`. The scanner spread filter defaults to `BOTKO_SCANNER_MAX_SPREAD_PCT=1.0`. Do not deploy this branch to Render yet.
