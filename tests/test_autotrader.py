import contextlib
import io
import os
import tempfile
import time
import unittest
from decimal import Decimal
from unittest.mock import Mock

from botko_engine.core.models import ExecutionFill
from botko_engine.exchanges.okx_client import OKXError
from botko_engine.orders.service import OrderService
from botko_engine.positions import PositionManager
from botko_engine.positions.exit_manager import ExitManager
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy
from botko_engine.trading.strategy_profile import StrategyProfile
from botko_engine.trading.autotrader import (
    AutoTrader, AutoTraderConfig, PENDING_KEY, STATE_NAMESPACE, okx_bar,
)

PAIR = "SOL-USDC"
TF_MS = 900_000


class FakeOKX:
    """Minimal OKX DEMO double: instant IOC fills at the limit price."""

    def __init__(self, harness):
        self.h = harness
        self.placed = []
        self.orders = {}
        self.fail_next_post = None
        self.allowed = {PAIR}
        self.bid = Decimal("100")
        self.ask = Decimal("100.1")
        self.demo_book = None
        self.ticker_calls = []
        self.base_available = Decimal("1000")

    def get_account_allowed_usdc_spot_pairs(self, **_):
        return frozenset(self.allowed)

    def require_account_allowed_usdc_spot_pair(self, instrument):
        value = str(instrument).upper()
        if value not in self.allowed:
            raise ValueError("not allowed")
        return value

    def get_instrument_rules(self, instrument):
        return {"state": "live", "quoteCcy": "USDC", "lotSz": "0.001", "tickSz": "0.01",
                "minSz": "0.01", "minNotional": "1"}

    def get_ticker(self, instrument, demo=False):
        self.ticker_calls.append(("DEMO" if demo else "LIVE", instrument))
        if demo and self.demo_book is not None:
            bid, ask = self.demo_book
            return {"data": [{"instId": instrument, "last": str(bid), "bidPx": str(bid), "askPx": str(ask)}]}
        return {"data": [{"instId": instrument, "last": str(self.bid), "bidPx": str(self.bid),
                          "askPx": str(self.ask)}]}

    def get_balance(self, currency=None):
        avail = "100000" if currency == "USDC" else str(self.base_available)
        return {"data": [{"details": [{"ccy": currency, "availBal": avail}]}]}

    def get_candles(self, instrument, bar, limit):
        now_ms = int(self.h.now * 1000)
        last_closed_start = (now_ms // TF_MS) * TF_MS - TF_MS
        rows = []
        for i in range(60):
            start = last_closed_start - (59 - i) * TF_MS
            rows.append([str(start), "100", str(self.h.candle_high), str(self.h.candle_low), "100",
                         "1", "100", "0", "1"])
        rows.append([str(last_closed_start + TF_MS), "100", "100", "100", "100", "1", "100", "0", "0"])
        return {"code": "0", "data": list(reversed(rows))[:max(limit, 1)] if limit < 61 else list(reversed(rows))}

    def place_limit_ioc_order(self, instrument, side, size, price, client_order_id):
        self.placed.append({"instrument": instrument, "side": side, "size": size, "price": price,
                            "clOrdId": client_order_id})
        order_id = f"ord-{len(self.placed)}"
        self.orders[client_order_id] = {"ordId": order_id, "instId": instrument, "clOrdId": client_order_id,
                                        "side": side, "size": size, "price": price}
        if self.fail_next_post is not None:
            exc, self.fail_next_post = self.fail_next_post, None
            raise exc
        return {"code": "0", "data": [{"sCode": "0", "ordId": order_id}]}

    def get_order_by_client_id(self, instrument, client_order_id):
        order = self.orders.get(client_order_id)
        if order is None:
            raise OKXError("OKX API error 51603: Order does not exist", code="51603")
        return {"code": "0", "data": [{"ordId": order["ordId"], "instId": instrument, "clOrdId": client_order_id}]}


class FakeAccounting:
    def __init__(self, okx, store):
        self.okx, self.store = okx, store
        self.sell_fill_limit = None  # simulate a thin DEMO book: partial SELL fills
        self.buy_fill_none = False   # simulate an IOC BUY that found no offers

    def sync_order(self, instrument, order_id):
        order = next(o for o in self.okx.orders.values() if o["ordId"] == order_id)
        qty = Decimal(order["size"])
        if order["side"] == "sell" and self.sell_fill_limit is not None:
            qty = min(qty, self.sell_fill_limit)
        if order["side"] == "buy" and self.buy_fill_none:
            return {"complete": True, "fills_inserted": 0}
        self.store.insert_fill(ExecutionFill(
            "OKX", "DEMO", instrument, order_id, order["clOrdId"], f"t-{order_id}", order["side"],
            qty, Decimal(order["price"]), Decimal("0"), "USDC", int(time.time() * 1000),
            base_currency=instrument.split("-")[0], quote_currency="USDC", net_base_qty=qty,
        ))
        return {"complete": True, "fills_inserted": 1}


class AutoTraderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # 10 s into a candle: BUY signals of the just-closed candle are fresh.
        self.now = (int(time.time() * 1000) // TF_MS * TF_MS + 10_000) / 1000
        self.candle_high = "100"
        self.candle_low = "100"
        self.env = {"BOTKO_ORDER_EXECUTION_ENABLED": True, "BOTKO_AUTO_TRADING_ENABLED": True}
        self.store = SQLiteStore(os.path.join(tmp.name, "botko.sqlite3"))
        self.store.save_engine_settings({
            "capital_usdc": "1000", "max_order_usdc": "100", "max_position_usdc": "300",
            "max_exposure_usdc": "1000", "max_open_positions": "4",
        }, 1000)
        self.okx = FakeOKX(self)
        self.accounting = FakeAccounting(self.okx, self.store)
        self.orders = OrderService(self.okx, self.accounting, max_quote_per_order=Decimal("100"),
                                   state_store=self.store)
        self.rsi = (50.0, 50.0)

    def make_trader(self, *, entry_mode="A", instruments=(PAIR,), **config):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=0, entry_mode=entry_mode)
        strategy = Apex612Strategy(lambda inst, bar, limit: self.okx.get_candles(inst, bar, limit),
                                   settings, state_store=self.store)

        def fake_rsi(closes):
            values = [50.0] * len(closes)
            values[-2], values[-1] = self.rsi
            return values

        strategy._rsi = fake_rsi
        trader = AutoTrader(
            okx=self.okx, store=self.store, order_service=self.orders, strategy=strategy,
            position_manager=PositionManager(self.store, prefixes=("BKS",)),
            exit_manager=ExitManager(self.store, namespace="TEST_AUTO_EXIT"),
            config=AutoTraderConfig(instruments=tuple(instruments), order_usdc=Decimal("50"), **config),
            clock=lambda: self.now, env_reader=lambda name: self.env.get(name, False),
        )
        self.orders._last_submit_monotonic = 0.0
        return trader, strategy

    def next_candle(self):
        self.now += TF_MS / 1000
        self.orders._last_submit_monotonic = 0.0

    def test_notifications_for_buy_sell_and_halt(self):
        trader, _ = self.make_trader()
        sent = []
        trader.notifier = sent.append
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.rsi = (50.0, 50.0)
        trader.run_cycle()                              # settle -> BUY message
        buy = [m for m in sent if "NÁKUP" in m]
        self.assertEqual(len(buy), 1)
        self.assertIn(PAIR, buy[0])
        self.orders._last_submit_monotonic = 0.0
        trader.manual_sell(PAIR)
        trader.run_cycle()                              # settle -> SELL message with P&L
        sell = [m for m in sent if "PREDAJ" in m]
        self.assertEqual(len(sell), 1)
        self.assertIn("ručný predaj", sell[0])
        self.assertTrue("Zisk" in sell[0] or "Strata" in sell[0])
        trader.halt("test")
        self.assertIn("ZASTAVENÝ", sent[-1])

    def test_partial_sell_sends_one_message_with_total(self):
        trader, _ = self.make_trader()
        sent = []
        trader.notifier = sent.append
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.rsi = (50.0, 50.0)
        trader.run_cycle()
        bought = trader.positions.get_open_position(PAIR).quantity
        self.accounting.sell_fill_limit = (bought / 3).quantize(Decimal("0.001"))
        self.orders._last_submit_monotonic = 0.0
        trader.manual_sell(PAIR)
        for _ in range(12):
            self.orders._last_submit_monotonic = 0.0
            trader.run_cycle()
            position = trader.positions.get_open_position(PAIR)
            if position is None or trader.is_dust(PAIR, position.quantity):
                break
        self.orders._last_submit_monotonic = 0.0
        trader.run_cycle()
        sell = [m for m in sent if "PREDAJ" in m]
        self.assertEqual(len(sell), 1, sent)
        self.assertIn("po kúskoch", sell[0])

    def test_pause_blocks_new_buys_but_still_sells(self):
        trader, _ = self.make_trader()
        sent = []
        trader.notifier = sent.append
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.rsi = (50.0, 50.0)
        trader.run_cycle()
        trader.set_paused(True)
        self.assertTrue(trader.status()["paused"])
        self.assertIn("PAUZA", sent[-1])
        self.orders._last_submit_monotonic = 0.0
        trader.manual_sell(PAIR)                     # selling still works while paused
        trader.run_cycle()
        self.assertIsNone(trader.positions.get_open_position(PAIR))
        placed = len(self.okx.placed)
        self.next_candle()
        self.rsi = (34.0, 36.0)                      # fresh BUY signal is ignored
        result = trader.run_cycle()
        self.assertEqual(len(self.okx.placed), placed)
        self.assertIn("Pauza", result["signals"][PAIR]["block_reason"])
        trader.set_paused(False)
        self.assertFalse(trader.status()["paused"])

    def test_market_filter_blocks_buys_when_btc_is_not_above_ema(self):
        from botko_engine.strategy.market_filter import MarketFilterSettings
        trader, _ = self.make_trader()
        trader.enable()
        # Fake BTC candles are flat (close == EMA), so "BTC above EMA" is false.
        trader.market_filter.settings = MarketFilterSettings(enabled=True, timeframe="1H", ema_len=20)
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertEqual(self.okx.placed, [])
        self.assertIn("Filter trhu", result["signals"][PAIR]["block_reason"])
        status = trader.status()["market_filter"]
        self.assertTrue(status["enabled"])
        self.assertFalse(status["ok"])
        trader.market_filter.settings = MarketFilterSettings(enabled=False)
        self.next_candle()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")

    def test_chop_filter_blocks_buys_and_reports_status(self):
        from botko_engine.strategy.chop_filter import ChopFilterSettings
        trader, _ = self.make_trader()
        trader.enable()
        # Fake candles are flat: no trend (no ADX) = no buy.
        trader.chop_filter = ChopFilterSettings(enabled=True)
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertEqual(self.okx.placed, [])
        self.assertIn("píle", result["signals"][PAIR]["block_reason"])
        self.assertTrue(trader.status()["chop_filter"]["enabled"])
        trader.chop_filter = ChopFilterSettings(enabled=False)
        self.next_candle()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")

    def test_compound_interest_sets_amount_and_parallel(self):
        from botko_engine.trading import compound
        trader, _ = self.make_trader()
        trader.enable()
        compound.save(self.store, enabled=True, start_usdc="240", parallel=3, now_ms=int(self.now * 1000) - 1)
        st = trader.compound_status(fresh=True)
        self.assertEqual((st["pool_usdc"], st["order_usdc"], st["parallel"]), ("240.00", "80.00", 3))
        self.assertEqual(trader.effective_parallel(), 3)
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        order = self.okx.placed[-1]
        self.assertAlmostEqual(float(order["size"]) * float(order["price"]), 80.0, delta=2.0)
        # A profitable sale since the start grows the amount of the next trade.
        self.rsi = (50.0, 50.0)
        trader.run_cycle()
        self.orders._last_submit_monotonic = 0.0
        self.okx.bid = Decimal("115")
        trader.manual_sell(PAIR)
        trader.run_cycle()
        st = trader.compound_status(fresh=True)
        self.assertGreater(Decimal(st["pool_usdc"]), Decimal("240"))
        self.assertGreater(Decimal(st["order_usdc"]), Decimal("80"))
        self.assertEqual(st["trades"], 1)
        # Above MAX OBJEDNÁVKA (100) the amount is capped and the owner is warned.
        compound.save(self.store, enabled=True, start_usdc="900", parallel=3, now_ms=int(self.now * 1000) + 1,
                      reset=True)
        st = trader.compound_status(fresh=True)
        self.assertEqual((st["order_usdc"], st["capped_by"]), ("100", "MAX OBJEDNÁVKA"))
        self.assertTrue(st["warnings"])
        compound.save(self.store, enabled=False, start_usdc="900", parallel=3, now_ms=int(self.now * 1000) + 2)
        trader.compound_status(fresh=True)        # the API refreshes the cache after every save
        self.assertEqual(trader.effective_order_usdc(), Decimal("50"))

    def test_order_above_limit_is_bought_at_the_limit(self):
        # A buy amount above MAX OBJEDNÁVKA used to be refused every time ("prekračuje DEMO limit").
        trader, _ = self.make_trader()
        import dataclasses
        trader.config = dataclasses.replace(trader.config, order_usdc=Decimal("250"))
        trader.enable()
        self.assertEqual(trader.effective_order_usdc(), Decimal("100"))
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        order = self.okx.placed[-1]
        self.assertLessEqual(float(order["size"]) * float(order["price"]), 100.0)
        self.assertGreater(float(order["size"]) * float(order["price"]), 95.0)

    def test_broken_notifier_never_breaks_trading(self):
        trader, _ = self.make_trader()

        def broken(text):
            raise RuntimeError("down")

        trader.notifier = broken
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.rsi = (50.0, 50.0)
        self.assertIn(trader.run_cycle()["state"], {"idle", "pausing"})
        self.assertIsNotNone(trader.positions.get_open_position(PAIR))   # BUY booked despite the error

    def test_daily_loss_limit_blocks_new_buys_and_notifies_once(self):
        self.store.save_engine_settings({"max_daily_loss_pct": "0.3"}, 2000)
        trader, _ = self.make_trader()
        sent = []
        trader.notifier = sent.append
        trader.manual_buy(PAIR, "50")
        trader.run_cycle()
        self.okx.bid = Decimal("90")                     # sell 10 % lower -> loss about 5 USDC
        self.orders._last_submit_monotonic = 0.0
        trader.manual_sell(PAIR)
        trader.run_cycle()
        self.next_candle()
        daily = trader.daily_loss_status()
        self.assertTrue(daily["blocked"])
        self.assertEqual(daily["limit_usdc"], "3.00")
        self.assertLess(Decimal(daily["realized_usdc"]), Decimal("-3"))
        trader.enable()
        self.okx.bid = Decimal("100")
        self.rsi = (34.0, 36.0)
        placed = len(self.okx.placed)
        trader.run_cycle()
        self.assertEqual(len(self.okx.placed), placed)  # no automatic BUY
        self.assertIn("Denný limit", trader.last_status["signals"][PAIR]["block_reason"])
        self.next_candle()
        trader.run_cycle()
        self.assertEqual(len([m for m in sent if "Denný limit straty" in m]), 1)
        self.assertTrue(trader.status()["daily_loss"]["blocked"])

    def test_daily_loss_limit_zero_is_off(self):
        self.store.save_engine_settings({"max_daily_loss_pct": "0"}, 2000)
        trader, _ = self.make_trader()
        trader.manual_buy(PAIR, "50")
        trader.run_cycle()
        self.okx.bid = Decimal("90")
        self.orders._last_submit_monotonic = 0.0
        trader.manual_sell(PAIR)
        trader.run_cycle()
        self.next_candle()
        self.assertFalse(trader.daily_loss_status()["blocked"])

    def test_disabled_by_default_sends_nothing(self):
        trader, _ = self.make_trader()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["state"], "disabled")
        self.assertEqual(self.okx.placed, [])

    def test_cycle_log_lines_only_on_change(self):
        import contextlib, io
        trader, _ = self.make_trader()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            trader.run_cycle()
            trader.run_cycle()
            trader.enable()
            self.rsi = (34.0, 36.0)
            trader.run_cycle()
        lines = [line for line in buffer.getvalue().splitlines() if line.startswith("[AUTOTRADER]")]
        self.assertEqual(len(lines), 2)
        self.assertIn("state=disabled", lines[0])
        self.assertIn("BUY_SUBMITTED", lines[1])
        self.assertIn("clOrdId=BKS", lines[1])

    def test_apply_profile_changes_running_bot(self):
        trader, strategy = self.make_trader()
        profile = StrategyProfile.from_dict({"instruments": [PAIR], "rsi_buy1_level": "30",
                                             "stop_loss_pct": "4", "order_usdc": "25",
                                             "hma_filter_enabled": False})
        trader.apply_profile(profile)
        self.assertEqual(strategy.settings.rsi_buy1_level, 30.0)
        self.assertFalse(strategy.settings.hma_filter_enabled)
        self.assertEqual(trader.exits.settings.stop_loss_pct, Decimal("4"))
        self.assertEqual(trader.config.order_usdc, Decimal("25"))
        # Trading still works with the new size.
        trader.enable()
        self.rsi = (29.0, 31.0)  # crosses the new BUY1 zone 30
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.assertEqual(self.okx.placed[0]["size"], "0.248")

    def test_timeframe_and_mode_locked_while_position_open(self):
        trader, strategy = self.make_trader()
        trader.enable()
        self.rsi = (34.0, 36.0)
        trader.run_cycle()
        self.rsi = (50.0, 50.0)
        trader.run_cycle()  # settle the BUY -> open BKS position
        self.assertTrue(trader.has_open_strategy_exposure())
        current = StrategyProfile.from_dict({"instruments": [PAIR], "timeframe": trader.config.timeframe})
        with self.assertRaises(ValueError):
            trader.apply_profile(StrategyProfile.from_dict({"timeframe": "1H"}, base=current))
        with self.assertRaises(ValueError):
            trader.apply_profile(StrategyProfile.from_dict({"entry_mode": "B"}, base=current))
        self.assertEqual(trader.config.timeframe, "15m")
        # Other changes (e.g. stop-loss) are still allowed with a position open.
        trader.apply_profile(StrategyProfile.from_dict({"stop_loss_pct": "1.5"}, base=current))
        self.assertEqual(trader.exits.settings.stop_loss_pct, Decimal("1.5"))

    def test_empty_pair_list_is_rejected(self):
        trader, _ = self.make_trader()
        with self.assertRaises(ValueError):
            trader.apply_profile(StrategyProfile.from_dict({"instruments": []}))

    def test_order_price_uses_demo_book_signals_use_live(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.okx.demo_book = (Decimal("100.2"), Decimal("100.3"))
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        # Limit capped at LIVE ask + slippage: 100.1 * 1.005 = 100.6005 -> 100.60
        self.assertEqual(self.okx.placed[0]["price"], "100.60")
        self.assertIn(("DEMO", PAIR), self.okx.ticker_calls)

    def test_order_price_uses_cheaper_demo_ask(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.okx.demo_book = (Decimal("99.8"), Decimal("99.9"))   # DEMO cheaper than LIVE 100.1
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        # 99.9 * 1.005 = 100.3995 -> 100.39
        self.assertEqual(self.okx.placed[0]["price"], "100.39")

    def test_no_buy_when_demo_book_is_above_live(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.okx.demo_book = (Decimal("101"), Decimal("101.1"))  # 1 % above LIVE 100.1
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertEqual(result["state"], "idle")
        self.assertEqual(self.okx.placed, [])
        self.assertIn("DEMO cena", result["errors"][PAIR])
        self.assertEqual(result["signals"][PAIR]["signal"], "BLOCKED")
        # The DEMO book comes back to LIVE while the signal is still fresh: BUY goes out.
        self.okx.demo_book = (Decimal("100.1"), Decimal("100.2"))
        self.now += 20
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")

    def test_no_buy_on_late_signal(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.now += 14 * 60  # pair switched on 14 minutes after the signal candle closed
        result = trader.run_cycle()
        self.assertEqual(self.okx.placed, [])
        self.assertIn("neskoro", result["errors"][PAIR])

    def test_manual_buy_refused_when_demo_book_above_live(self):
        trader, _ = self.make_trader()
        self.okx.demo_book = (Decimal("102"), Decimal("102.1"))
        with self.assertRaises(ValueError) as ctx:
            trader.manual_buy(PAIR, "20")
        self.assertIn("DEMO cena", str(ctx.exception))
        self.assertEqual(self.okx.placed, [])

    def test_order_price_falls_back_to_live_when_demo_book_fails(self):
        trader, _ = self.make_trader()
        trader.enable()
        original = self.okx.get_ticker

        def flaky(instrument, demo=False):
            if demo:
                raise OKXError("demo book down")
            return original(instrument)

        self.okx.get_ticker = flaky
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.assertEqual(self.okx.placed[0]["price"], "100.60")

    def test_empty_demo_book_blocks_buy(self):
        # 19. 12.: EURC/ENA/XMSTR had no DEMO offers; a BUY was sent at the LIVE
        # price and silently never filled. Now it is refused before sending.
        trader, _ = self.make_trader()
        trader.enable()
        original = self.okx.get_ticker

        def empty(instrument, demo=False):
            if demo:
                return {"code": "0", "data": [{"instId": instrument, "last": "", "askPx": "", "bidPx": ""}]}
            return original(instrument)

        self.okx.get_ticker = empty
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertEqual(self.okx.placed, [])
        self.assertIn("nemá pre tento pár žiadne ponuky", result["signals"][PAIR]["block_reason"])
        self.okx.get_ticker = original           # offers are back while the signal is fresh
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")

    def test_unfilled_buy_is_logged_and_shown(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.accounting.buy_fill_none = True
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            trader.run_cycle()
        self.assertIn("BUY_NOT_FILLED", out.getvalue())
        self.assertEqual(trader.status()["last_unfilled"]["instrument"], PAIR)
        self.assertIsNone(trader.positions.get_open_position(PAIR))

    def test_scanner_marks_empty_demo_book(self):
        trader, _ = self.make_trader()

        def tickers(demo=False):
            if demo:
                return {"data": [{"instId": PAIR, "askPx": "", "bidPx": ""}]}
            return {"data": [{"instId": PAIR, "askPx": "100", "bidPx": "99.9"}]}

        self.okx.get_spot_tickers = tickers
        book = trader.scan_market([PAIR])["rows"][0]["book"]
        self.assertTrue(book["demo_empty"])
        self.assertFalse(book["ok"])

    def test_parallel_trade_limit_blocks_new_pairs_only(self):
        self.okx.allowed = {PAIR, "ETH-USDC", "BTC-USDC"}
        trader, _ = self.make_trader(instruments=(PAIR, "ETH-USDC", "BTC-USDC"), max_parallel_trades=1)
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["instrument"], PAIR)
        self.rsi = (50.0, 50.0)
        trader.run_cycle()  # settle the fill -> 1 open position
        self.orders._last_submit_monotonic = 0.0
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertEqual(result["state"], "idle")
        self.assertEqual(len(self.okx.placed), 1)
        self.assertIn("Limit paralelných obchodov (1/1)", result["signals"]["ETH-USDC"]["block_reason"])
        self.assertEqual(result["signals"]["ETH-USDC"]["signal"], "BLOCKED")

    def test_parallel_trade_limit_validation(self):
        for bad in (0, 6):
            with self.assertRaises(ValueError):
                AutoTraderConfig(instruments=(PAIR,), max_parallel_trades=bad).validate()

    def test_scanner_shows_demo_vs_live_gap(self):
        trader, _ = self.make_trader()

        def tickers(demo=False):
            ask, bid = ("101.1", "98") if demo else ("100", "100")
            return {"data": [{"instId": PAIR, "askPx": ask, "bidPx": bid}, {"instId": "X-USDC"}]}

        self.okx.get_spot_tickers = tickers
        row = trader.scan_market([PAIR])["rows"][0]
        self.assertEqual(row["book"]["buy_gap_pct"], "1.10")
        self.assertEqual(row["book"]["sell_gap_pct"], "-2.00")
        self.assertFalse(row["book"]["ok"])
        self.okx.get_spot_tickers = lambda demo=False: {"data": [{"instId": PAIR, "askPx": "100.2", "bidPx": "99.9"}]}
        self.assertTrue(trader.scan_market([PAIR])["rows"][0]["book"]["ok"])
        self.assertEqual(self.okx.placed, [])

    def test_scanner_works_without_tickers(self):
        trader, _ = self.make_trader()

        def broken(demo=False):
            raise OKXError("down")

        self.okx.get_spot_tickers = broken
        self.assertIsNone(trader.scan_market([PAIR])["rows"][0]["book"])

    def test_scanner_reports_all_pairs_without_ordering(self):
        self.okx.allowed = {PAIR, "ETH-USDC"}
        trader, _ = self.make_trader(instruments=(PAIR,))
        trader.enable()
        self.rsi = (34.0, 36.0)
        trader.run_cycle()
        self.rsi = (50.0, 50.0)
        trader.run_cycle()  # settle -> SOL position open
        placed = len(self.okx.placed)
        self.rsi = (34.0, 36.0)
        scan = trader.scan_market(["ETH-USDC", PAIR])
        self.assertEqual(len(self.okx.placed), placed)  # the scanner never orders
        rows = {r["instrument"]: r for r in scan["rows"]}
        self.assertEqual(set(rows), {PAIR, "ETH-USDC"})
        self.assertTrue(rows[PAIR]["traded"])
        self.assertFalse(rows["ETH-USDC"]["traded"])
        self.assertEqual(rows["ETH-USDC"]["signal"], "BUY")
        self.assertIn("position", rows[PAIR])
        self.assertNotIn("position", rows["ETH-USDC"])
        self.assertEqual(scan["open_auto_positions"], 1)
        self.assertEqual([z["level"] for z in scan["zones"]], [35.0, 40.0, 52.0])
        self.assertIs(trader.last_scan, scan)

    def _fake_volume_fib(self):
        from botko_engine.strategy.volume_fib import VolumeFibSettings
        harness = self

        class FakeVF:
            def __init__(self):
                self.settings = VolumeFibSettings()
                self.dust_checker = None
                self.buy = False
                self.exit_reason = ""
                self.live_stop = None
                self.take_profit = None
                self.marks = []

            def refresh_active_positions(self):
                pass

            def evaluate(self, instrument, tf, **_):
                ts = str((int(harness.now * 1000) // TF_MS) * TF_MS - TF_MS)
                return {"signal": "BUY" if self.buy else "WAIT", "buy": self.buy, "sell": False,
                        "signal_candle_ts": ts, "price": 100, "buy_zone": "All Green",
                        "block_reason": "", "signal_note": "Objem SILNÝ"}

            def exit_decision(self, position, tf):
                return {"reason": self.exit_reason, "candle_ts": "1", "live_stop": self.live_stop,
                        "live_take_profit": self.take_profit}

            def mark_buy(self, instrument, candle_ts=""):
                self.marks.append(("buy", instrument))

            def mark_sell(self, instrument, candle_ts=""):
                self.marks.append(("sell", instrument))

        return FakeVF()

    def test_volume_fib_strategy_trades_with_its_own_rules(self):
        trader, apex = self.make_trader()
        vf = self._fake_volume_fib()
        trader.strategies["VOLUME_FIB"] = vf
        trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "VOLUME_FIB"}))
        self.assertIs(trader.strategy, vf)
        trader.enable()
        self.rsi = (34.0, 36.0)          # an APEX BUY must NOT matter any more
        self.assertEqual(trader.run_cycle()["state"], "idle")
        self.assertEqual(self.okx.placed, [])
        vf.buy = True
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        vf.buy = False
        self.rsi = (50.0, 50.0)
        trader.run_cycle()               # settle -> mark_buy on the Volume+Fib strategy
        self.assertEqual(vf.marks, [("buy", PAIR)])
        # Timeframe stays locked while the position is open.
        with self.assertRaises(ValueError):
            trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "VOLUME_FIB",
                                                            "timeframe": "1H"}))
        self.orders._last_submit_monotonic = 0.0
        self.assertEqual(trader.run_cycle()["state"], "idle")   # no exit yet (APEX SL is not used)
        vf.exit_reason = "HA_EXIT"
        result = trader.run_cycle()
        self.assertEqual((result["action"], result["reason"]), ("SELL_SUBMITTED", "HA_EXIT"))

    def test_strategy_switch_with_open_position_hands_it_to_new_strategy(self):
        trader, apex = self.make_trader()
        vf = self._fake_volume_fib()
        trader.strategies["VOLUME_FIB"] = vf
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")   # APEX buys
        self.rsi = (50.0, 50.0)
        trader.run_cycle()                                                 # settle the BUY
        self.assertTrue(trader.has_open_strategy_exposure())
        trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "VOLUME_FIB"}))
        self.assertIs(trader.strategy, vf)
        self.orders._last_submit_monotonic = 0.0
        vf.exit_reason = "HA_EXIT"                                         # the new strategy sells it
        result = trader.run_cycle()
        self.assertEqual((result["action"], result["reason"]), ("SELL_SUBMITTED", "HA_EXIT"))
        # While that SELL waits to be reconciled, the strategy cannot be switched.
        self.assertTrue(trader.has_order_in_flight())
        with self.assertRaises(ValueError):
            trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "APEX_RSI"}))

    def test_volume_fib_live_fixed_stop(self):
        trader, _ = self.make_trader()
        vf = self._fake_volume_fib()
        trader.strategies["VOLUME_FIB"] = vf
        trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "VOLUME_FIB"}))
        trader.enable()
        vf.buy = True
        trader.run_cycle()
        vf.buy = False
        trader.run_cycle()
        self.orders._last_submit_monotonic = 0.0
        vf.live_stop = 100.5            # bid 100 <= fixed stop -> immediate exit
        result = trader.run_cycle()
        self.assertEqual(result["reason"], "LIVE_STOP")

    def test_scanner_shows_every_strategy_with_one_candle_download_per_pair(self):
        from botko_engine.strategy.trend import HmaStrategy, PsarStrategy
        trader, _ = self.make_trader()
        calls = []
        original = self.okx.get_candles

        def counting(inst, bar, limit):
            calls.append((inst, bar))
            return original(inst, bar, limit)

        self.okx.get_candles = counting
        for key, cls in (("PSAR", PsarStrategy), ("HMA", HmaStrategy)):
            trader.strategies[key] = cls(lambda inst, bar, limit: self.okx.get_candles(inst, bar, limit))
        trader.strategies["APEX_RSI"].candle_reader = lambda inst, bar, limit: self.okx.get_candles(inst, bar, limit)
        self.rsi = (34.0, 36.0)
        row = trader.scan_market([PAIR])["rows"][0]
        self.assertEqual(list(row["strategies"]), ["APEX_RSI", "PSAR", "HMA"])
        self.assertTrue(row["strategies"]["APEX_RSI"]["active"])
        self.assertIn("RSI 36.0", row["strategies"]["APEX_RSI"]["summary"])
        self.assertIn(row["strategies"]["PSAR"]["signal"], {"WAIT", "BUY", "BLOCKED", "NO_DATA"})
        self.assertEqual(len(calls), 1)          # shared by all three strategies
        self.assertEqual(self.okx.placed, [])    # scanner never orders

    def test_dust_remainder_is_not_shown_as_position(self):
        trader, _ = self.make_trader()
        self.store.insert_fill(ExecutionFill(
            "OKX", "DEMO", PAIR, "o-dust", "BKSDUST1", "t-dust", "buy", Decimal("0.001"), Decimal("100"),
            Decimal("0"), "USDC", 1000, base_currency="SOL", quote_currency="USDC", net_base_qty=Decimal("0.001")))
        self.assertFalse(trader.is_dust_cached(PAIR, Decimal("0.001")))   # no rules cached yet
        scan = trader.scan_market([PAIR])                                  # minSz 0.01 -> dust
        self.assertNotIn("position", scan["rows"][0])
        self.assertEqual(scan["open_auto_positions"], 0)
        self.assertTrue(trader.is_dust_cached(PAIR, Decimal("0.001")))

    def test_psar_strategy_slot_and_live_take_profit(self):
        trader, _ = self.make_trader()
        sar = self._fake_volume_fib()
        trader.strategies["PSAR"] = sar
        trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "PSAR"}))
        self.assertIs(trader.strategy, sar)
        self.assertEqual(trader.status()["strategy_label"], "Parabolic SAR")
        trader.enable()
        sar.buy = True
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        sar.buy = False
        trader.run_cycle()
        self.orders._last_submit_monotonic = 0.0
        sar.take_profit = 101.0          # bid 100 < TP -> hold
        self.assertEqual(trader.run_cycle()["state"], "idle")
        sar.take_profit = 99.5           # bid 100 >= TP -> sell
        self.assertEqual(trader.run_cycle()["reason"], "TAKE_PROFIT")

    def test_swing_fib_buy_limit_never_pays_more_and_ignores_candle_age(self):
        trader, _ = self.make_trader()
        sf = self._fake_volume_fib()
        trader.strategies["SWING_FIB"] = sf
        trader.apply_profile(StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "SWING_FIB",
                                                         "timeframe": "45m"}))
        trader.enable()
        base_eval = sf.evaluate
        sf.evaluate = lambda inst, tf, **kw: {**base_eval(inst, tf), "limit_price": sf.limit}
        self.now += 600            # late in the candle: a limit buy is not a stale candle signal
        sf.buy, sf.limit = True, 99.0
        result = trader.run_cycle()   # LIVE ask 100.1 is above the limit 99: wait, no order
        self.assertEqual(result["state"], "idle")
        self.assertEqual(self.okx.placed, [])
        self.assertIn("nad nákupným limitom", result["signals"][PAIR]["block_reason"])
        sf.limit = 100.5
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.assertLessEqual(Decimal(self.okx.placed[-1]["price"]), Decimal("100.5"))
        sf.buy = False
        trader.run_cycle()
        self.orders._last_submit_monotonic = 0.0
        sf.live_stop, sf.live_stop_reason = 100.2, "PROFIT_LOCK"
        orig = sf.exit_decision
        sf.exit_decision = lambda pos, tf: {**orig(pos, tf), "live_stop_reason": sf.live_stop_reason}
        self.assertEqual(trader.run_cycle()["reason"], "PROFIT_LOCK")

    def test_45m_timeframe_only_for_swing_fib(self):
        with self.assertRaises(ValueError):
            StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "HMA", "timeframe": "45m"})
        profile = StrategyProfile.from_dict({"instruments": [PAIR], "strategy": "SWING_FIB", "timeframe": "45m"})
        self.assertEqual(profile.timeframe, "45m")

    def test_unknown_extra_strategy_is_rejected(self):
        with self.assertRaises(ValueError):
            AutoTrader(okx=self.okx, store=self.store, order_service=self.orders, strategy=Mock(),
                       position_manager=PositionManager(self.store, prefixes=("BKS",)),
                       exit_manager=ExitManager(self.store), config=AutoTraderConfig(instruments=(PAIR,)),
                       extra_strategies={"MAGIC": Mock()})

    def test_manual_buy_becomes_bot_position_and_manual_sell_closes_it(self):
        trader, strategy = self.make_trader()
        # Works even with the auto-trading switch OFF (owner's own decision).
        result = trader.manual_buy(PAIR, "30")
        self.assertEqual((result["action"], result["reason"]), ("BUY_SUBMITTED", "MANUAL_BUY"))
        self.assertTrue(self.okx.placed[0]["clOrdId"].startswith("BKS"))
        self.assertEqual(self.okx.placed[0]["size"], "0.298")      # 30 / 100.60
        trader.run_cycle()                                          # settle while disabled
        self.assertIn("SOL", strategy.active_positions)
        self.orders._last_submit_monotonic = 0.0
        with self.assertRaises(ValueError):
            trader.manual_buy(PAIR, "30")                           # already holding
        result = trader.manual_sell(PAIR)
        self.assertEqual((result["action"], result["reason"]), ("SELL_SUBMITTED", "MANUAL_SELL"))
        self.assertEqual(self.okx.placed[1]["side"], "sell")
        self.assertEqual(self.okx.placed[1]["size"], "0.298")
        trader.run_cycle()
        self.assertNotIn("SOL", strategy.active_positions)
        self.assertIsNone(trader.positions.get_open_position(PAIR))
        self.orders._last_submit_monotonic = 0.0
        with self.assertRaises(ValueError):
            trader.manual_sell(PAIR)                                # nothing left

    def test_manual_orders_respect_guards(self):
        trader, _ = self.make_trader()
        with self.assertRaises(ValueError):
            trader.manual_buy(PAIR, "0.5")
        with self.assertRaises(ValueError):
            trader.manual_buy("BTC-USDC", "20")                     # not allowed for the account
        self.env["BOTKO_ORDER_EXECUTION_ENABLED"] = False
        with self.assertRaises(PermissionError):
            trader.manual_buy(PAIR, "20")
        self.env["BOTKO_ORDER_EXECUTION_ENABLED"] = True
        trader.manual_buy(PAIR, "20")
        with self.assertRaises(ValueError):                         # order still in flight
            trader.manual_sell(PAIR)
        self.assertEqual(len(self.okx.placed), 1)

    def test_manual_sell_of_manual_bko_position(self):
        trader, _ = self.make_trader()
        self.orders.submit_limit_ioc(instrument=PAIR, side="buy", size="0.2", price="100.6")
        self.orders._last_submit_monotonic = 0.0
        with self.assertRaises(ValueError):
            trader.manual_sell(PAIR, "AUTO")                        # the bot owns nothing here
        result = trader.manual_sell(PAIR, "MANUAL")
        self.assertEqual(result["reason"], "MANUAL_SELL")
        self.assertTrue(self.okx.placed[-1]["clOrdId"].startswith("BKO"))
        self.assertEqual((self.okx.placed[-1]["side"], self.okx.placed[-1]["size"]), ("sell", "0.2"))

    def test_enable_requires_both_environment_flags(self):
        trader, _ = self.make_trader()
        self.env["BOTKO_AUTO_TRADING_ENABLED"] = False
        with self.assertRaises(PermissionError):
            trader.enable()
        self.assertFalse(trader.switch_on())

    def test_env_flag_off_stops_trading_even_with_switch_on(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.env["BOTKO_ORDER_EXECUTION_ENABLED"] = False
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["state"], "disabled")
        self.assertEqual(self.okx.placed, [])

    def test_full_buy_then_rsi_sell_lifecycle(self):
        trader, strategy = self.make_trader()
        trader.enable()
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertEqual(result["action"], "BUY_SUBMITTED")
        self.assertEqual(len(self.okx.placed), 1)
        buy = self.okx.placed[0]
        self.assertTrue(buy["clOrdId"].startswith("BKS"))
        self.assertEqual(buy["side"], "buy")
        # 50 USDC at ask 100.1 * 1.005 = 100.6005 -> tick 100.60 -> 0.497 SOL (lot 0.001)
        self.assertEqual(buy["price"], "100.60")
        self.assertEqual(buy["size"], "0.497")

        self.rsi = (50.0, 50.0)
        trader.run_cycle()  # settles the BUY
        self.assertIn("SOL", strategy.active_positions)
        self.assertEqual(strategy.entries_filled["SOL"], 1)

        self.next_candle()
        self.rsi = (71.0, 69.0)
        result = trader.run_cycle()
        self.assertEqual(result["action"], "SELL_SUBMITTED")
        self.assertEqual(result["reason"], "RSI_SELL")
        sell = self.okx.placed[1]
        self.assertEqual((sell["side"], sell["size"]), ("sell", "0.497"))
        self.assertTrue(sell["clOrdId"].startswith("BKS"))

        self.next_candle()
        self.rsi = (50.0, 50.0)
        trader.run_cycle()  # settles the SELL
        self.assertNotIn("SOL", strategy.active_positions)
        self.assertTrue(strategy.awaiting_fresh_buy["SOL"])
        self.assertEqual(trader.status()["exits_in_progress"], {})
        self.assertIsNone(self.store.get_unresolved_order_intent())

    def test_rejected_buy_is_not_retried_on_same_candle(self):
        trader, _ = self.make_trader()
        trader.enable()
        # The amount is capped to MAX OBJEDNÁVKA, but no money is left in the DEMO account.
        self.okx.get_balance = lambda currency=None: {"data": [{"details": [{"ccy": currency, "availBal": "1"}]}]}
        self.rsi = (34.0, 36.0)
        first = trader.run_cycle()
        self.assertIn(PAIR, first["errors"])
        self.orders._last_submit_monotonic = 0.0
        second = trader.run_cycle()
        self.assertEqual(second["state"], "idle")
        self.assertEqual(self.okx.placed, [])
        self.assertTrue(trader.switch_on())

    def test_unknown_post_blocks_then_reconciles_and_marks_buy(self):
        trader, strategy = self.make_trader()
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.okx.fail_next_post = TimeoutError("simulated timeout")
        result = trader.run_cycle()
        self.assertEqual(result["action"], "BUY_SUBMITTED")
        pending = self.store.get_unresolved_order_intent()
        self.assertEqual(pending["status"], "UNKNOWN")
        self.assertNotIn("SOL", strategy.active_positions)

        trader.run_cycle()
        self.assertIn("SOL", strategy.active_positions)
        self.assertIsNone(self.store.get_unresolved_order_intent())
        self.assertEqual(len(self.okx.placed), 1)  # never re-sent

    def test_live_stop_loss_sells_strategy_position(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.store.insert_fill(ExecutionFill(
            "OKX", "DEMO", PAIR, "ord-x", "BKSOPEN", "t-x", "buy", Decimal("1"), Decimal("100"),
            Decimal("0"), "USDC", int(self.now * 1000), base_currency="SOL", quote_currency="USDC",
            net_base_qty=Decimal("1"),
        ))
        self.okx.bid = Decimal("97")  # below 2.55 % SL from 100
        result = trader.run_cycle()
        self.assertEqual(result["action"], "SELL_SUBMITTED")
        self.assertEqual(result["reason"], "LIVE_STOP")
        self.assertEqual(Decimal(self.okx.placed[0]["size"]), Decimal("1"))

    def test_manual_bko_position_is_never_sold(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.store.insert_fill(ExecutionFill(
            "OKX", "DEMO", PAIR, "ord-m", "BKOMANUAL", "t-m", "buy", Decimal("1"), Decimal("100"),
            Decimal("0"), "USDC", int(self.now * 1000), base_currency="SOL", quote_currency="USDC",
            net_base_qty=Decimal("1"),
        ))
        self.okx.bid = Decimal("50")
        trader.run_cycle()
        self.assertFalse(any(order["side"] == "sell" for order in self.okx.placed))

    def test_insufficient_balance_on_exit_halts_engine(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.store.insert_fill(ExecutionFill(
            "OKX", "DEMO", PAIR, "ord-x", "BKSOPEN", "t-x", "buy", Decimal("1"), Decimal("100"),
            Decimal("0"), "USDC", int(self.now * 1000), base_currency="SOL", quote_currency="USDC",
            net_base_qty=Decimal("1"),
        ))
        self.okx.base_available = Decimal("0.5")
        self.okx.bid = Decimal("97")
        result = trader.run_cycle()
        self.assertEqual(result["state"], "halted")
        self.assertFalse(trader.switch_on())
        self.assertIn("Exit", trader.status()["halted_reason"])

    def test_repeated_cycle_errors_halt_engine(self):
        trader, _ = self.make_trader()
        trader.enable()
        self.okx.get_account_allowed_usdc_spot_pairs = Mock(side_effect=OKXError("down"))
        for _ in range(4):
            self.assertEqual(trader.run_cycle()["state"], "error")
        self.assertTrue(trader.switch_on())
        self.assertEqual(trader.run_cycle()["state"], "halted")
        self.assertFalse(trader.switch_on())

    def test_kill_switch_still_settles_order_in_flight(self):
        trader, strategy = self.make_trader()
        trader.enable()
        self.rsi = (34.0, 36.0)
        self.okx.fail_next_post = TimeoutError("simulated timeout")
        trader.run_cycle()
        trader.disable()
        self.assertEqual(trader.run_cycle()["state"], "disabled")
        self.assertIn("SOL", strategy.active_positions)
        self.assertEqual(self.store.load_strategy_states(STATE_NAMESPACE).get(PENDING_KEY), {})
        self.assertEqual(len(self.okx.placed), 1)

    def test_stale_signal_is_skipped(self):
        trader, _ = self.make_trader()
        trader.enable()
        trader._signal_is_fresh = lambda ts: False
        self.rsi = (34.0, 36.0)
        result = trader.run_cycle()
        self.assertIn(PAIR, result["errors"])
        self.assertEqual(self.okx.placed, [])

    def test_mode_b_adds_entries_in_zone_order(self):
        trader, strategy = self.make_trader(entry_mode="B")
        trader.enable()
        self.rsi = (39.0, 41.0)  # BUY2 crosses while flat: mode B needs BUY1 first
        self.assertEqual(trader.run_cycle()["state"], "idle")
        self.assertEqual(self.okx.placed, [])

        self.next_candle()
        self.rsi = (34.0, 36.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.rsi = (50.0, 50.0)
        trader.run_cycle()
        self.assertEqual(strategy.entries_filled["SOL"], 1)

        self.next_candle()
        self.rsi = (39.0, 41.0)
        self.assertEqual(trader.run_cycle()["action"], "BUY_SUBMITTED")
        self.rsi = (50.0, 50.0)
        trader.run_cycle()
        self.assertEqual(strategy.entries_filled["SOL"], 2)
        self.assertEqual(len(self.okx.placed), 2)

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            AutoTraderConfig(instruments=()).validate()
        with self.assertRaises(ValueError):
            AutoTraderConfig(instruments=("BTC-USDT",)).validate()
        with self.assertRaises(ValueError):
            AutoTraderConfig(instruments=(PAIR,), max_slippage_pct=Decimal("10")).validate()
        AutoTraderConfig(instruments=(PAIR,)).validate()

    def test_okx_bar_normalization(self):
        self.assertEqual(okx_bar("1h"), "1H")
        self.assertEqual(okx_bar("15M"), "15m")
        self.assertEqual(okx_bar("4H"), "4H")


if __name__ == "__main__":
    unittest.main()
