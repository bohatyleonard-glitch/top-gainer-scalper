# APEX-BACKTEST

Independent historical simulator for the APEX RSI + HMA strategy.

## Safety and isolation
- Uses only public OKX market-data endpoints.
- Does not accept or need OKX API keys, Telegram tokens, or account credentials.
- Does not place, amend, or cancel orders.
- Runs as a separate Render Web Service from the live/demo APEX bot.
- The existing `main.py` is not imported or modified.

## Render setup
Create a second **Web Service** from the same GitHub repository:
- Branch: `apex-backtest` (after reviewing this branch) or merge this folder into the desired deployment branch.
- Root Directory: `apex_backtest`
- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn app:app --host 0.0.0.0 --port $PORT`

Set the Render environment variable `APEX_BACKTEST_TOKEN` to a long random secret (at least 32 characters). The dashboard asks for this token before starting a test; the API and CSV export reject requests without it.

## First-pass assumptions
- Timeframe: 15m; only completed candles create signals.
- Default universe: the 16 initial symbols listed in the APEX source, not a reconstructed historical Top-20 universe.
- Entry: next 15m candle open after a confirmed BUY signal.
- RSI: Wilder/TradingView-style RSI(14), BUY cross-ups 30/40/50, SELL cross-down 60.
- HMA filter: HMA(65), close source, one-bar slope, price must be on the bullish side; neutral blocks entry.
- SL: 1.20%; TTP: activate at +1.00%, trailing distance 0.35%.
- Fees: 0.10% on entry and exit. Slippage is an explicit simulation assumption (default 0.05% each side).
- Maximum four simultaneous positions; position budget follows the source's free-cash / max-parallel allocation, capped at 1,000 USDC.
- BE comparison: activation at +0.60%, stop at +0.45% gross above entry, with fees still deducted separately. This is the separately agreed test scenario, not the current main.py BE formula.
- OHLC candles cannot reveal the exact order of intrabar highs and lows. The simulator applies a conservative stop-first rule where possible and reports ambiguous bars.

## Important limitation
The APEX bot updates its liquid Top-20 universe dynamically. This first backtest uses the supplied/current fixed symbol list and therefore has survivorship/universe bias. Results are exploratory, not a guarantee of future performance.
