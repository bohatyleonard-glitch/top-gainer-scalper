# BOTKO ENGINE v1.1 – APEX 6.12 RSI signal integration (DEMO only)

This build is a development integration package based on Botko Engine v1.0 and the supplied APEX 6.12 (3 RSI zones) source. It is **not approved for live trading or unattended automated trading**.

## Included
- Botko v1.0 OKX EEA DEMO client, account-specific EEA SPOT/USDC allowlist, SQLite store, fill-based accounting and guarded order service.
- HTTP Basic authentication for dashboard and data endpoints.
- New `botko_engine/strategy/apex_612.py` module containing APEX 6.12 RSI calculation and signal logic: TradingView-style Wilder RSI, optional SMA/EMA/RMA smoothing, normal/Heikin-Ashi closes, BUY1/BUY2/BUY3 crossovers, RSI SELL crossunder, confirmed-candle selection, fresh-buy-after-exit state, cooldown and 15m filter for sub-15m timeframes.
- Protected read-only `POST /api/strategy/evaluate` endpoint. It returns a signal preview and explicitly returns `order_submitted=false`.
- Strategy module has no access to the order service and cannot submit orders. `BOTKO_ORDER_EXECUTION_ENABLED` remains `0` by default.

## Important differences / not yet ported
- This is still a **non-autonomous development build**. APEX's RSI signal evaluator and read-only scanner are present, and position-protection monitoring is being replayed from confirmed candles. The complete autonomous BUY/SELL cycle, risk-manager integration (including the intended parallel-position and total-budget limits), and end-to-end strategy-to-order state synchronization are not yet connected or approved.
- The original APEX 6.12 source contains an optional HMA 65 rising-slope BUY filter. Botko now includes the same optional HMA trend filter (configurable period 2–200); it remains disabled by default, matching the original source default.
- A read-only TOP 20 liquidity scanner ranks only instruments enabled for the connected OKX EEA DEMO account as SPOT/USDC, using fresh 24h quote-volume tickers. The list is shown in the Botko dashboard and refreshed periodically; it does not place orders.
- APEX UI settings persistence, Telegram actions and dashboard are not copied. Botko dashboard remains the Botko dashboard.
- The Botko order service currently supports guarded limit IOC orders; this integration does not translate an APEX BUY/SELL signal into an order.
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
2. Port position lifecycle and protective exits into the Botko engine without allowing strategy code to place orders directly.
3. Add a dedicated execution adapter for the intended order types and reconcile every order by `ordId`, `clOrdId` and individual `tradeId` fills.
4. Test partial fills, timeout/unknown POST outcomes, restart recovery, duplicate prevention, fee-in-base and fee-in-quote cases.
5. Validate monthly CSV against actual OKX DEMO history and the intended Blockpit import format.
6. Run a supervised OKX DEMO end-to-end test before considering any further activation.

## Environment
Copy `.env.example` to `.env` and set the DEMO credentials and dashboard credentials. For Render, mount persistent disk and set `BOTKO_DB_PATH=/var/data/botko_engine.sqlite3`. Keep `BOTKO_MODE=DEMO` and `BOTKO_ORDER_EXECUTION_ENABLED=0`.
