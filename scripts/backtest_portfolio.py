"""Read-only synchronized APEX 6.12 portfolio backtest over OKX EEA SPOT/USDC pairs.

Example:
  python scripts/backtest_portfolio.py --instruments SOL-USDC,SUI-USDC,DOGE-USDC --since 2026-10-01
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal

from botko_engine.config import Settings
from botko_engine.exchanges.okx_client import OKXClient
from botko_engine.exit_manager import ExitSettings
from botko_engine.portfolio_backtest import ApexPortfolioBacktest, PortfolioBacktestConfig
from botko_engine.scanner import TopLiquidityScanner
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.strategy.apex_612 import Apex612Settings


def _utc_ms(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use ISO-8601 date/time, e.g. 2026-10-01 or 2026-10-01T00:00:00Z") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def main():
    parser = argparse.ArgumentParser(description="Read-only APEX multi-pair SPOT/USDC portfolio backtest")
    parser.add_argument("--instruments", help="Comma-separated OKX EEA account-enabled SPOT/USDC pairs; defaults to the current scanner-ranked universe")
    parser.add_argument("--top", type=int, default=20, help="Number of scanner-ranked pairs when --instruments is omitted (1-100)")
    parser.add_argument("--since", required=True, type=_utc_ms, help="UTC ISO date/time")
    parser.add_argument("--until", type=_utc_ms, help="UTC ISO date/time; defaults to now")
    parser.add_argument("--balance", help="Initial simulated USDC balance; defaults to saved dashboard capital")
    parser.add_argument("--max-order", help="BUY cap per order; defaults to saved dashboard setting")
    parser.add_argument("--max-position", help="Per-instrument exposure cap; defaults to saved dashboard setting")
    parser.add_argument("--max-exposure", help="Total portfolio exposure cap; defaults to saved dashboard setting")
    parser.add_argument("--max-open-positions", type=int, help="Maximum simultaneous positions (1-10)")
    parser.add_argument("--risk-per-trade", help="Risk percentage of equity per trade")
    parser.add_argument("--usdc-reserve", help="USDC reserve percentage")
    parser.add_argument("--fee-per-side", default="0.1", help="Fee percentage per side (default 0.1)")
    parser.add_argument("--slippage-per-side", default="0.05", help="Adverse slippage percentage per side (default 0.05)")
    args = parser.parse_args()

    settings = Settings.from_env()
    client = OKXClient(settings)  # DEMO credentials/config required; market data calls remain read-only.
    if args.instruments:
        instruments = tuple(dict.fromkeys(x.strip().upper() for x in args.instruments.split(",") if x.strip()))
        if not instruments or len(instruments) > 100:
            parser.error("Provide between 1 and 100 unique instruments")
        if any(x.count("-") != 1 or not x.endswith("-USDC") for x in instruments):
            parser.error("Only SPOT instruments quoted in USDC are accepted")
        allowed = client.get_account_allowed_usdc_spot_pairs()
        rejected = [p for p in instruments if p not in allowed]
        if rejected:
            parser.error("Not enabled for this OKX EEA DEMO account as SPOT/USDC: " + ", ".join(rejected))
    else:
        if not 1 <= args.top <= 100:
            parser.error("--top must be between 1 and 100")
        ranked = TopLiquidityScanner(client, limit=args.top).scan()
        instruments = tuple(row["instrument"] for row in ranked)
        if not instruments:
            parser.error("The scanner returned no eligible EEA SPOT/USDC pairs")

    store = SQLiteStore(settings.database_path)
    saved_strategy = store.get_strategy_config("apex_612_rsi")
    saved_exits = store.get_strategy_config("botko_exit_settings")
    saved_risk = store.get_strategy_config("botko_risk_settings")
    strategy = Apex612Settings(**saved_strategy) if saved_strategy else Apex612Settings()
    strategy.validate()
    exits = ExitSettings(**saved_exits) if saved_exits else ExitSettings()
    risk = saved_risk or {}

    def chosen(flag, key, fallback):
        value = getattr(args, flag)
        return Decimal(str(value if value is not None else risk.get(key, fallback)))

    balance = chosen("balance", "max_total_exposure_usdc", "1000")
    config = PortfolioBacktestConfig(
        initial_balance_usdc=balance,
        max_order_usdc=chosen("max_order", "max_order_usdc", "100"),
        max_position_usdc=chosen("max_position", "max_position_usdc", "250"),
        max_total_exposure_usdc=chosen("max_exposure", "max_total_exposure_usdc", "1000"),
        max_open_positions=(args.max_open_positions if args.max_open_positions is not None
                            else int(risk.get("max_open_positions", 4))),
        risk_per_trade_pct=chosen("risk_per_trade", "risk_per_trade_pct", "1"),
        usdc_reserve_pct=chosen("usdc_reserve", "usdc_reserve_pct", "1"),
        fee_per_side_pct=Decimal(args.fee_per_side),
        slippage_per_side_pct=Decimal(args.slippage_per_side),
    )
    until = args.until or int(datetime.now(timezone.utc).timestamp() * 1000)
    histories = {}
    lot_sizes, min_sizes, min_notionals = {}, {}, {}
    for pair in instruments:
        rules = client.get_instrument_rules(pair)
        lot_sizes[pair] = rules.get("lotSz", "0.00000001")
        min_sizes[pair] = rules.get("minSz", "0.00000001")
        min_notionals[pair] = rules.get("minNotional", "0")
        histories[pair] = client.fetch_historical_candles(
            pair, bar="15m", since_ms=args.since, until_ms=until,
            page_size=300, max_pages=200, max_candles=50_000,
        )

    result = ApexPortfolioBacktest(
        strategy_settings=strategy, exit_settings=exits, config=config,
        lot_sizes=lot_sizes, min_sizes=min_sizes, min_notionals=min_notionals,
    ).run(histories)
    print("Mode: SIMULATION ONLY (no orders submitted)")
    print("Instruments: " + ", ".join(result.instruments))
    print(f"Confirmed candles per instrument: {result.candles_per_instrument}")
    print(f"Closed trades: {len(result.trades)}")
    print(f"Initial capital: {result.initial_balance_usdc:.4f} USDC")
    print(f"Final equity: {result.final_equity_usdc:.4f} USDC")
    print(f"Net simulated PnL: {result.net_profit_usdc:.4f} USDC")
    print(f"Win rate: {result.win_rate_pct:.2f}%")
    print(f"Profit factor: {result.profit_factor if result.profit_factor is not None else 'N/A'}")
    print(f"Maximum drawdown: {result.max_drawdown_pct:.2f}%")
    print(f"Expectancy: {result.expectancy_usdc:.4f} USDC/trade")
    print(f"Blocked entries by shared limits or invalid stops: {result.blocked_entries}")
    print(f"Open positions at end: {len(result.open_positions)}")
    for pos in result.open_positions:
        print(f"  {pos['instrument']}: qty={pos['quantity']} entry={pos['entry_price']} marked={pos['marked_value_usdc']} USDC")
    print(f"Risk limits: order={config.max_order_usdc}, position={config.max_position_usdc}, "
          f"portfolio={config.max_total_exposure_usdc} USDC, max positions={config.max_open_positions}, "
          f"risk/trade={config.risk_per_trade_pct}%")
    print(f"Assumptions: {config.fee_per_side_pct}% fee/side; "
          f"{config.slippage_per_side_pct}% adverse slippage/side")
    print("Strategy settings: "
          f"RSI={strategy.rsi_len}; BUY1={strategy.rsi_buy1_level}; "
          f"BUY2={strategy.rsi_buy2_level}; BUY3={strategy.rsi_buy3_level}; "
          f"SELL={strategy.rsi_sell_level}; smoothing={strategy.rsi_smooth_type}/{strategy.rsi_smooth_len}; "
          f"HMA={'ON' if strategy.hma_enabled else 'OFF'}/{strategy.hma_period}; "
          f"cooldown={strategy.reentry_cooldown_sec}s")
    print("Exit settings: "
          f"SL={'ON' if exits.stop_loss_enabled else 'OFF'}/{exits.stop_loss_pct}%; "
          f"BE={'ON' if exits.break_even_enabled else 'OFF'}/{exits.break_even_activation_pct}% "
          f"(reserve {exits.break_even_reserve_pct}%); "
          f"TTP={'ON' if exits.trailing_enabled else 'OFF'}/{exits.trailing_activation_pct}% "
          f"(gap {exits.trailing_gap_pct}%)")

    print("Per-instrument results:")
    for pair in result.instruments:
        pair_trades = [trade for trade in result.trades if trade.instrument == pair]
        pair_wins = [trade for trade in pair_trades if trade.net_pnl_usdc > 0]
        pair_losses = [trade for trade in pair_trades if trade.net_pnl_usdc < 0]
        pair_profit = sum((trade.net_pnl_usdc for trade in pair_trades), Decimal("0"))
        gross_win = sum((trade.net_pnl_usdc for trade in pair_wins), Decimal("0"))
        gross_loss = -sum((trade.net_pnl_usdc for trade in pair_losses), Decimal("0"))
        pair_pf = gross_win / gross_loss if gross_loss else None
        avg_win = gross_win / len(pair_wins) if pair_wins else Decimal("0")
        avg_loss = gross_loss / len(pair_losses) if pair_losses else Decimal("0")
        print(
            f"  {pair}: trades={len(pair_trades)}, "
            f"win_rate={(Decimal(len(pair_wins)) / len(pair_trades) * 100 if pair_trades else Decimal('0')):.2f}%, "
            f"net={pair_profit:.4f} USDC, PF={pair_pf if pair_pf is not None else 'N/A'}, "
            f"avg_win={avg_win:.4f}, avg_loss={avg_loss:.4f} USDC"
        )

    print("Exit reasons:")
    for reason in sorted({trade.exit_reason for trade in result.trades}):
        reason_trades = [trade for trade in result.trades if trade.exit_reason == reason]
        reason_pnl = sum((trade.net_pnl_usdc for trade in reason_trades), Decimal("0"))
        print(f"  {reason}: trades={len(reason_trades)}, net={reason_pnl:.4f} USDC")
    print("Note: historical simulation is not a guarantee of future performance.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
