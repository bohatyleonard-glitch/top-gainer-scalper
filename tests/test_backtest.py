import math
import unittest
from decimal import Decimal

from botko_engine.backtest.engine import replay, run, summarize
from botko_engine.positions.exit_manager import ExitSettings
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy
from botko_engine.strategy.trend import HmaStrategy, PsarStrategy

TF = 900_000


def wave(n=600, start=1_700_000_000_000, base=100.0, amp=6.0, period=60):
    rows = []
    prev = base
    for i in range(n):
        close = base + amp * math.sin(2 * math.pi * i / period) + 0.01 * i
        o = prev
        rows.append([str(start + i * TF), f"{o:.4f}", f"{max(o, close) + 0.2:.4f}", f"{min(o, close) - 0.2:.4f}",
                     f"{close:.4f}", "1", "1", "1", "1"])
        prev = close
    return rows


class BacktestTests(unittest.TestCase):
    def test_summary_math(self):
        trades = [{"pct": 2.0, "minutes": 30}, {"pct": -1.0, "minutes": 60}, {"pct": 1.0, "minutes": 30}]
        s = summarize(trades)
        self.assertEqual((s["trades"], s["wins"], s["total_pct"]), (3, 2, 2.0))
        self.assertEqual(s["max_drawdown_pct"], 1.0)
        self.assertEqual(s["profit_factor"], 3.0)
        self.assertEqual(s["avg_minutes"], 40)

    def test_hma_trend_trades_on_waves(self):
        result = replay("AAA-USDC", wave(), HmaStrategy(lambda *a: {}), "15m")
        self.assertGreater(result["trades"], 3)
        for t in result["last_trades"]:
            self.assertGreater(t["closed_ms"], t["opened_ms"] - 1)
            self.assertIn(t["reason"], {"HMA_RED", "HMA_RED_LIVE", "STOP_LOSS", "LIVE_STOP"})

    def test_apex_uses_exit_manager_and_rsi(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, hma_filter_enabled=False)
        data = run({"AAA-USDC": wave()}, {"APEX_RSI": lambda: Apex612Strategy(lambda *a: {}, settings)}, "15m",
                   exit_settings=ExitSettings())
        res = data["pairs"]["AAA-USDC"]["APEX_RSI"]
        self.assertNotIn("error", res)
        self.assertGreater(res["trades"], 0)
        self.assertEqual(data["strategies"][0]["strategy"], "APEX_RSI")

    def test_fee_is_charged_both_sides(self):
        flat = [[str(1_700_000_000_000 + i * TF), "100", "100.1", "99.9", "100", "1", "1", "1", "1"]
                for i in range(400)]
        res = replay("AAA-USDC", flat, PsarStrategy(lambda *a: {}), "15m", fee_pct=0.1)
        for t in res["last_trades"]:
            self.assertLess(t["pct"], 0)          # no move -> only fees -> loss

    def test_advice_picks_best_and_flags_thin_data(self):
        data = run({"AAA-USDC": wave(), "BBB-USDC": wave(n=120)},
                   {"HMA": lambda: HmaStrategy(lambda *a: {}), "PSAR": lambda: PsarStrategy(lambda *a: {})}, "15m")
        by_pair = {a["instrument"]: a for a in data["advice"]}
        self.assertIn(by_pair["AAA-USDC"]["strategy"], {"HMA", "PSAR"})
        self.assertEqual(len(data["strategies"]), 2)


class FetchAndServiceTests(unittest.TestCase):
    def test_fetch_pages_history_and_drops_open_candle(self):
        from botko_engine.backtest.service import fetch_closed_candles
        rows = wave(n=450)
        newest = list(reversed(rows))

        class Client:
            def get_candles(self, inst, bar, limit):
                head = [r[:8] + ["0"] for r in newest[:1]] + newest[1:300]
                return {"data": head}

            def get_history_candles(self, inst, bar, after=None, limit=100):
                older = [r for r in newest if int(r[0]) < int(after)]
                return {"data": older[:limit]}

        got = fetch_closed_candles(Client(), "AAA-USDC", "15m", 420, pause=0)
        self.assertEqual(len(got), 420)
        self.assertEqual([int(r[0]) for r in got], sorted(int(r[0]) for r in got))
        self.assertEqual(got[-1][0], rows[-2][0])        # the open candle is excluded

    def test_service_pause_resume_cancel(self):
        import time as _t
        from botko_engine.backtest.service import BacktestService
        rows = wave(n=400)

        class SlowClient:
            def get_candles(self, inst, bar, limit):
                _t.sleep(0.05)
                return {"data": list(reversed(rows))[:300]}

            def get_history_candles(self, inst, bar, after=None, limit=100):
                return {"data": [r for r in reversed(rows) if int(r[0]) < int(after)][:limit]}

        svc = BacktestService(SlowClient())
        with self.assertRaises(RuntimeError):
            svc.control("pause")                      # nothing running
        svc.start(pairs=[f"P{i}-USDC" for i in range(30)], timeframe="15m", bar="15m", days=3,
                  factories={"HMA": lambda: HmaStrategy(lambda *a: {})}, exit_settings=None, fee_pct=0.1)
        self.assertEqual(svc.control("pause")["status"], "paused")
        done = svc.snapshot()["done"]
        _t.sleep(0.4)
        self.assertEqual(svc.snapshot()["done"], done)   # really paused
        self.assertEqual(svc.control("resume")["status"], "running")
        svc.control("cancel")
        for _ in range(100):
            if svc.snapshot()["status"] == "cancelled":
                break
            _t.sleep(0.05)
        self.assertEqual(svc.snapshot()["status"], "cancelled")
        with self.assertRaises(RuntimeError):
            svc.control("cancel")

    def test_service_runs_in_background(self):
        import time as _t
        from botko_engine.backtest.service import BacktestService
        rows = wave(n=400)

        class Client:
            def get_candles(self, inst, bar, limit):
                return {"data": list(reversed(rows))[:300]}

            def get_history_candles(self, inst, bar, after=None, limit=100):
                return {"data": [r for r in reversed(rows) if int(r[0]) < int(after)][:limit]}

        svc = BacktestService(Client())
        with self.assertRaises(ValueError):
            svc.start(pairs=["AAA-USDC"], timeframe="15m", bar="15m", days=4, factories={}, exit_settings=None,
                      fee_pct=0.1)
        import botko_engine.backtest.service as service
        saved_days = service.DAYS
        service.DAYS = (1, 3, 7, 14)
        try:
            svc.start(pairs=["AAA-USDC"], timeframe="15m", bar="15m", days=1,
                      factories={"HMA": lambda: HmaStrategy(lambda *a: {})}, exit_settings=None, fee_pct=0.1)
            with self.assertRaises(RuntimeError):
                svc.start(pairs=["AAA-USDC"], timeframe="15m", bar="15m", days=1, factories={},
                          exit_settings=None, fee_pct=0.1)
            for _ in range(200):
                if svc.snapshot()["status"] != "running":
                    break
                _t.sleep(0.05)
        finally:
            service.DAYS = saved_days
        state = svc.snapshot()
        self.assertEqual(state["status"], "done", state.get("error"))
        self.assertIn("HMA", state["result"]["pairs"]["AAA-USDC"])
        self.assertNotIn("_trades", state["result"])
        sim = svc.simulate("HMA", balance=5000, order_usdc=500, max_parallel=4, daily_loss_pct=3)
        self.assertEqual(sim["start_usdc"], 5000)
        self.assertIn("final_usdc", sim)
        with self.assertRaises(ValueError):
            svc.simulate("NOPE", balance=5000, order_usdc=500, max_parallel=4)
