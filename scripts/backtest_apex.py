"""Run a read-only, fee/slippage-aware APEX 6.12 historical replay.

Example:
  python scripts/backtest_apex.py --instrument SOL-USDC --since 2026-10-01
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal

from botko_engine.backtest import ApexBacktest, BacktestConfig
from botko_engine.config import Settings
from botko_engine.exchanges.okx_client import OKXClient
from botko_engine.exit_manager import ExitSettings
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.strategy.apex_612 import Apex612Settings


def _utc_ms(value: str) -> int:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use ISO-8601 date/time, for example 2026-10-01 or 2026-10-01T00:00:00Z") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only APEX 6.12 SPOT/USDC backtest")
    parser.add_argument("--instrument", required=True, help="Account-enabled EEA SPOT pair, e.g. SOL-USDC")
    parser.add_argument("--since", required=True, type=_utc_ms, help="UTC ISO date/time")
    parser.add_argument("--until", type=_utc_ms, help="UTC ISO date/time; defaults to now")
    parser.add_argument("--balance", default="1000", help="Initial simulated USDC balance")
    parser.add_argument("--order-size", default="100", help="Fixed simulated quote size per entry")
    parser.add_argument("--fee-per-side", default="0.1", help="Fee percentage charged on each side")
    parser.add_argument("--slippage-per-side", default="0.05", help="Adverse slippage percentage on each side")
    args = parser.parse_args()

    settings = Settings.from_env()
    store = SQLiteStore(settings.database_path)
    saved_strategy = store.get_strategy_config("apex_612_rsi")
    saved_exits = store.get_strategy_config("botko_exit_settings")
    strategy_settings = Apex612Settings(**saved_strategy) if saved_strategy else Apex612Settings()
    strategy_settings.validate()
    levels = (strategy_settings.rsi_buy1_level, strategy_settings.rsi_buy2_level, strategy_settings.rsi_buy3_level, strategy_settings.rsi_sell_level)
    if not (levels[0] < levels[1] < levels[2] < levels[3]):
        raise ValueError("RSI levels must be ordered BUY1 < BUY2 < BUY3 < SELL")
    exit_settings = ExitSettings(**saved_exits) if saved_exits else ExitSettings()
    client = OKXClient(settings)
    until_ms = args.until or int(datetime.now(timezone.utc).timestamp() * 1000)
    candles = client.fetch_historical_candles(
        args.instrument.upper(), bar="15m", since_ms=args.since, until_ms=until_ms,
        page_size=300, max_pages=200, max_candles=50_000,
    )
    config = BacktestConfig(
        initial_balance_usdc=Decimal(args.balance),
        order_quote_usdc=Decimal(args.order_size),
        fee_per_side_pct=Decimal(args.fee_per_side),
        slippage_per_side_pct=Decimal(args.slippage_per_side),
    )
    result = ApexBacktest(
        instrument=args.instrument, strategy_settings=strategy_settings,
        exit_settings=exit_settings, config=config,
    ).run(candles)

    print(f"Instrument: {result.instrument}")
    print(f"Confirmed candles: {result.candles_tested}")
    print(f"Closed trades: {len(result.trades)}")
    print(f"Net simulated PnL: {result.net_profit_usdc:.4f} USDC")
    print(f"Final equity: {result.final_equity_usdc:.4f} USDC")
    print(f"Win rate: {result.win_rate_pct:.2f}%")
    print(f"Profit factor: {result.profit_factor if result.profit_factor is not None else 'N/A'}")
    print(f"Maximum drawdown: {result.max_drawdown_pct:.2f}%")
    print(f"Expectancy: {result.expectancy_usdc:.4f} USDC/trade")
    print(f"Open simulated quantity: {result.open_position_quantity}")
    print(f"Unfilled final signal: {result.pending_action or 'none'}")
    print(f"Entries blocked by missing stop: {result.blocked_entries}")
    print("Strategy settings: " + ("SQLite dashboard settings" if saved_strategy else "APEX defaults"))
    print("Exit settings: " + ("SQLite dashboard settings" if saved_exits else "Botko defaults"))
    print(f"Assumptions: {config.fee_per_side_pct}% fee/side; {config.slippage_per_side_pct}% adverse slippage/side")
    for trade in result.trades:
        print(
            f"{trade.entry_timestamp_ms}->{trade.exit_timestamp_ms} "
            f"{trade.exit_reason}: PnL {trade.net_pnl_usdc:.4f} USDC "
            f"({trade.return_pct:.3f}%), hold {trade.holding_candles} candles"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
