import math
import unittest
from types import SimpleNamespace

from botko_engine.backtest.engine import replay
from botko_engine.strategy.candles45 import MS_45M, aggregate_45m, read_candles
from botko_engine.strategy.swing_fib import SwingFibSettings, SwingFibStrategy, simulate
from botko_engine.trading.strategy_profile import RECOMMENDED, StrategyProfile

class approx:
    def __init__(self, value):
        self.value = value

    def __eq__(self, other):
        return other is not None and math.isclose(float(other), self.value, rel_tol=1e-6)

    def __repr__(self):
        return f"approx({self.value})"


TF = 900_000
T0 = 1_766_000_000_000 // MS_45M * MS_45M


def candle(i, o, h, low, c, confirm="1"):
    return [str(T0 + i * TF), str(o), str(h), str(low), str(c), "1", "1", "1", confirm]


def base_rows():
    """Flat at 100, a 5 % drop to 95, a close 3 % above the dno, one quiet candle."""
    rows = [candle(i, 100, 100.2, 99.8, 100) for i in range(30)]
    rows.append(candle(30, 100, 100, 95, 95.5))      # vrchol 100 (body top) -> dno 95
    rows.append(candle(31, 95.5, 98, 95.4, 98))      # close 98 >= 95 * 1.03: dno confirmed
    rows.append(candle(32, 97, 97.1, 96.9, 97))
    return rows


class Feed:
    def __init__(self, rows):
        self.rows = rows

    def __call__(self, inst, bar, limit):
        return {"code": "0", "data": list(reversed(self.rows))}


def strategy(rows, **settings):
    return SwingFibStrategy(Feed(rows), SwingFibSettings(**settings))



def _position(entry, opened):
    return SimpleNamespace(instrument="SOL-USDC", average_entry_price=entry, opened_at_ms=opened)


def _bought(rows, **settings):
    s = strategy(rows, **settings)
    s.evaluate("SOL-USDC", "15m")
    s.mark_buy("SOL-USDC", str(T0 + 32 * TF))
    return s



class SwingFibTests(unittest.TestCase):
    def test_buy_limit_after_confirmed_dno(self):
        rows = base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")]
        ev = strategy(rows).evaluate("SOL-USDC", "15m")
        assert ev["signal"] == "BUY" and ev["buy"]
        assert ev["limit_price"] == approx(95 * 1.003)       # 15m: dno + 0.3 %
        assert ev["setup"]["tp"] == approx(95 + 0.45 * 5)    # dno + 45 % of the drop
        assert ev["setup"]["sl"] == approx(95 * 0.99)        # 1 % under the dno
        assert "Nákupný limit" in ev["signal_note"]

    def test_waits_above_limit_and_blocks_under_stop(self):
        above = strategy(base_rows() + [candle(33, 97, 97, 96, 96, "0")]).evaluate("SOL-USDC", "15m")
        assert not above["buy"] and above["signal"] == "WAIT" and above["limit_price"]
        under = strategy(base_rows() + [candle(33, 97, 97, 93.9, 94, "0")]).evaluate("SOL-USDC", "15m")
        assert not under["buy"] and under["signal"] == "BLOCKED" and under["limit_price"] is None

    def test_manual_buffer_and_per_timeframe_table(self):
        rows = base_rows() + [candle(33, 97, 97, 96, 96, "0")]
        assert strategy(rows, buf_mode="MANUAL", buf_pct=0.5).evaluate("X-USDC", "15m")["limit_price"] \
            == approx(95 * 1.005)
        assert strategy(rows, buf_15m=0.8).evaluate("X-USDC", "15m")["limit_price"] == approx(95 * 1.008)

    def test_limit_cancelled_at_target_or_after_wait(self):
        hit = base_rows() + [candle(33, 97, 97.5, 96.9, 97)]          # target 97.25 traded first
        assert strategy(hit).evaluate("X-USDC", "15m")["limit_price"] is None
        slow = base_rows() + [candle(33 + i, 97, 97.1, 96.9, 97) for i in range(3)]
        assert strategy(slow, wait_bars=2).evaluate("X-USDC", "15m")["limit_price"] is None
        assert strategy(slow, wait_bars=20).evaluate("X-USDC", "15m")["limit_price"] is not None

    def test_small_drop_and_max_drop_are_skipped(self):
        assert strategy(base_rows(), min_leg_pct=6).evaluate("X-USDC", "15m")["limit_price"] is None
        assert strategy(base_rows(), min_leg_pct=4, max_leg_pct=4.5).evaluate("X-USDC", "15m")["limit_price"] is None

    def test_exit_stop_then_profit_lock_with_trailing(self):
        fill_ts = T0 + 33 * TF
        rows = base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")]
        s = _bought(rows)
        entry = 95.285
        d = s.exit_decision(_position(entry, fill_ts + 60_000), "15m")
        assert d["live_stop"] == approx(95 * 0.99) and d["live_stop_reason"] == "LIVE_STOP"
        assert d["live_take_profit"] is None and d["reason"] == ""
        # The price reaches the target 97.25 and then 99: the stop locks and trails 1 % under the top.
        s.candle_reader = Feed(base_rows() + [candle(33, 97, 97, 95.1, 96), candle(34, 96, 97.3, 96, 97.2),
                                              candle(35, 97.2, 99, 97.1, 98.9), candle(36, 98.9, 99, 98.5, 98.6, "0")])
        d = s.exit_decision(_position(entry, fill_ts + 60_000), "15m")
        assert d["detail"]["locked"] and d["live_stop"] == approx(99 * 0.99)
        assert d["live_stop_reason"] == "PROFIT_LOCK" and d["reason"] == ""
        # A closed candle under the locked stop sells with the profit-lock reason.
        s.candle_reader = Feed(base_rows() + [candle(33, 97, 97, 95.1, 96), candle(34, 96, 97.3, 96, 97.2),
                                              candle(35, 97.2, 99, 97.1, 97.5)])
        d = s.exit_decision(_position(entry, fill_ts + 60_000), "15m")
        assert d["reason"] == "PROFIT_LOCK" and d["live_stop"] == approx(98.01)

    def test_live_candle_locks_profit_at_least_at_target(self):
        fill_ts = T0 + 33 * TF
        s = _bought(base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")])
        s.candle_reader = Feed(base_rows() + [candle(33, 97, 97, 95.1, 96), candle(34, 96, 97.26, 96, 97.1, "0")])
        d = s.exit_decision(_position(95.285, fill_ts + 60_000), "15m")
        assert d["detail"]["locked"] and d["live_stop"] == approx(97.25)

    def test_fixed_target_without_lock(self):
        s = _bought(base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")], lock_enabled=False)
        d = s.exit_decision(_position(95.285, T0 + 33 * TF + 60_000), "15m")
        assert d["live_take_profit"] == approx(97.25) and d["live_stop"] == approx(94.05)

    def test_exit_levels_recovered_without_stored_setup_and_manual_buy_gets_a_stop(self):
        rows = base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")]
        s = strategy(rows)
        d = s.exit_decision(_position(95.285, T0 + 33 * TF + 60_000), "15m")
        assert d["detail"]["target"] == approx(97.25)
        manual = s.exit_decision(_position(150.0, T0 + 33 * TF + 60_000), "15m")
        assert manual["detail"]["setup"] is None and manual["live_stop"] == approx(150 * (1 - 1.3 / 100))

    def test_setup_survives_restart_and_is_cleared_on_sell(self):
        class Store:
            def __init__(self):
                self.data = {}

            def load_strategy_states(self, name):
                return dict(self.data.get(name, {}))

            def save_strategy_state(self, name, key, state, *_):
                self.data.setdefault(name, {})[key] = dict(state)

        store = Store()
        rows = base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")]
        s = SwingFibStrategy(Feed(rows), SwingFibSettings(), state_store=store)
        s.evaluate("SOL-USDC", "15m")
        s.mark_buy("SOL-USDC", str(T0 + 32 * TF))
        again = SwingFibStrategy(Feed(rows), SwingFibSettings(), state_store=store)
        assert again.setups["SOL"]["tp"] == approx(97.25)
        again.mark_sell("SOL-USDC", str(T0 + 40 * TF))
        assert SwingFibStrategy(Feed(rows), SwingFibSettings(), state_store=store).setups == {}

    def test_heikin_ashi_mode_runs_on_ha_swings(self):
        rows = base_rows() + [candle(33, 97, 97, 95.1, 95.2, "0")]
        ev = strategy(rows, candle_type="heikin_ashi").evaluate("SOL-USDC", "15m")
        assert ev["signal"] in {"BUY", "WAIT", "BLOCKED"} and ev["strategy"] == "SWING_FIB"

    def test_aggregate_45m_aligned_and_forming(self):
        rows = [candle(i, 10 + i, 11 + i, 9 + i, 10.5 + i) for i in range(1, 8)]   # starts mid-group
        rows[-1][8] = "0"
        out = aggregate_45m(list(reversed(rows)))
        assert [int(r[0]) % MS_45M for r in out] == [0, 0]       # day-aligned 45m groups
        newest, full = out
        assert newest[8] == "0" and int(newest[0]) == T0 + 6 * TF          # 1 of 3 candles, forming
        assert full[8] == "1" and int(full[0]) == T0 + 3 * TF               # dropped the partial first group
        assert full[1] == "13" and float(full[2]) == 16 and float(full[3]) == 12 and full[4] == "15.5"
        seen = []
        res = read_candles(lambda i, b, n: seen.append((b, n)) or {"code": "0", "data": list(reversed(rows))},
                           "SOL-USDC", "45m", 100)
        assert seen == [("15m", 300)] and len(res["data"]) == 2

    def test_backtest_fills_the_limit_on_the_next_candle(self):
        rows = base_rows() + [candle(33, 97, 97, 95.1, 95.8), candle(34, 95.8, 97.4, 95.7, 97.3),
                              candle(35, 97.3, 97.5, 97.2, 97.4), candle(36, 97.4, 97.5, 97.3, 97.4)]
        s = SwingFibStrategy(lambda *a: {}, SwingFibSettings(lock_enabled=False))
        r = replay("SOL-USDC", [x[:8] for x in rows], s, "15m", warmup=31, keep_trades=True)
        assert r["trades"] == 1
        trade = r["all_trades"][0]
        assert trade["entry"] == approx(95 * 1.003) and trade["reason"] == "TAKE_PROFIT"
        assert trade["exit"] == approx(97.25)

    def test_simulate_matches_profile_settings(self):
        profile = StrategyProfile.from_dict({**StrategyProfile.defaults().as_dict(), **RECOMMENDED["SWING_FIB"],
                                             "strategy": "SWING_FIB"})
        s = profile.swing_fib_settings()
        assert profile.timeframe == "45m" and s.buffer_pct("45m") == 0.5 and s.lock_enabled
        real = [{"ts": T0 + i * TF, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0} for i in range(40)]
        assert simulate(real, real, s, "45m")["pending"] is None


if __name__ == "__main__":
    unittest.main()
