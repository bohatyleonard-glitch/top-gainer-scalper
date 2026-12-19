import unittest

from botko_engine.backtest.account_sim import simulate

H = 3_600_000
T0 = 1_766_000_000_000  # some day, noon-ish


def t(inst, open_h, close_h, pct):
    return {"instrument": inst, "opened_ms": T0 + open_h * H, "closed_ms": T0 + close_h * H, "pct": pct}


class AccountSimTests(unittest.TestCase):
    def test_simple_money(self):
        r = simulate([t("A", 0, 1, 2.0), t("B", 2, 3, -1.0)], balance=5000, order_usdc=500, max_parallel=2)
        self.assertEqual(r["taken"], 2)
        self.assertEqual(r["pnl_usdc"], 5.0)           # +10 -5
        self.assertEqual(r["final_usdc"], 5005.0)
        self.assertEqual(r["win_rate_pct"], 50.0)
        self.assertEqual(r["max_drawdown_usdc"], 5.0)

    def test_parallel_limit_skips(self):
        trades = [t("A", 0, 5, 1.0), t("B", 1, 5, 1.0), t("C", 2, 5, 1.0), t("D", 6, 7, 1.0)]
        r = simulate(trades, balance=5000, order_usdc=500, max_parallel=2)
        self.assertEqual(r["taken"], 3)
        self.assertEqual(r["skipped"]["parallel"], 1)

    def test_money_and_exposure(self):
        trades = [t("A", 0, 5, 1.0), t("B", 1, 5, 1.0), t("C", 2, 5, 1.0)]
        r = simulate(trades, balance=1000, order_usdc=500, max_parallel=5)
        self.assertEqual((r["taken"], r["skipped"]["money"]), (2, 1))
        r = simulate(trades, balance=10000, order_usdc=500, max_parallel=5, max_exposure_usdc=500)
        self.assertEqual((r["taken"], r["skipped"]["money"]), (1, 2))

    def test_daily_loss_limit_stops_buys_until_next_day(self):
        trades = [t("A", 0, 1, -10.0), t("B", 2, 3, 5.0), t("C", 26, 27, 5.0)]
        # -50 USDC on 1000 = 5 % >= 3 % limit -> B skipped, C on next day taken
        r = simulate(trades, balance=1000, order_usdc=500, max_parallel=3, daily_loss_pct=3)
        self.assertEqual(r["skipped"]["daily_limit"], 1)
        self.assertEqual(r["taken"], 2)
        self.assertEqual(r["final_usdc"], 975.0)

    def test_same_pair_not_twice(self):
        r = simulate([t("A", 0, 5, 1.0), t("A", 1, 2, 1.0)], balance=5000, order_usdc=500, max_parallel=3)
        self.assertEqual(r["skipped"]["same_pair"], 1)

    def test_compound_grows_the_amount(self):
        trades = [t("A", 0, 1, 10.0), t("B", 2, 3, 10.0)]
        flat = simulate(trades, balance=1000, order_usdc=500, max_parallel=2)
        comp = simulate(trades, balance=1000, order_usdc=1, max_parallel=2, compound=True)
        self.assertEqual(flat["final_usdc"], 1100.0)
        self.assertEqual(comp["final_usdc"], 1102.5)        # +50, then 1050 / 2 = 525 -> +52.5
        self.assertEqual(comp["last_order_usdc"], 525.0)

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            simulate([], balance=0, order_usdc=1, max_parallel=1)


if __name__ == "__main__":
    unittest.main()
