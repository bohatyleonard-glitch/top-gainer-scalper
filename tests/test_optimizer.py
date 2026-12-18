import math
import random
import unittest

from botko_engine.backtest.optimizer import VARIANTS, candidates, optimize, score

TF = 1_800_000


def series(n, seed=1, drift=0.0):
    random.seed(seed)
    out, p = [], 100.0
    for i in range(n):
        o = p
        p *= math.exp(random.gauss(drift, 0.006))
        h, l = max(o, p) * 1.002, min(o, p) * 0.998
        out.append([str(i * TF), f"{o:.6f}", f"{h:.6f}", f"{l:.6f}", f"{p:.6f}", "500", "1", "1"])
    return out


class OptimizerTests(unittest.TestCase):
    def test_every_variant_is_a_valid_profile(self):
        expected = sum(len(v) for v in VARIANTS.values())
        self.assertEqual(len(candidates("30m")), expected)

    def test_score_splits_search_and_check(self):
        cand = {"id": "HMA:x", "strategy": "HMA", "label": "x", "settings": {}}
        trades = {"A-USDC": [{"pct": 2.0, "opened_ms": 10, "closed_ms": 20},
                             {"pct": -1.0, "opened_ms": 30, "closed_ms": 40},
                             {"pct": 1.5, "opened_ms": 100, "closed_ms": 110}],
                  "B-USDC": [{"pct": -3.0, "opened_ms": 105, "closed_ms": 120}]}
        r = score(cand, trades, split_ms=50)
        self.assertEqual((r["search_pct"], r["check_pct"]), (1.0, -1.5))
        self.assertFalse(r["verified"])           # lost in the check part
        self.assertEqual(r["suggested_pairs"], ["A-USDC"])
        self.assertEqual(r["profit_factor"], 0.88)

    def test_optimize_ranks_verified_first(self):
        data = {"A-USDC": series(420, 1, 0.001), "B-USDC": series(420, 2, -0.001)}
        out = optimize(data, "30m", strategies=("HMA", "PSAR"))
        rows = out["candidates"]
        self.assertEqual(len(rows), len(VARIANTS["HMA"]) + len(VARIANTS["PSAR"]))
        flags = [r["verified"] for r in rows]
        self.assertEqual(flags, sorted(flags, reverse=True))
        self.assertTrue(all(r["errors"] == 0 for r in rows))
        self.assertIn("HMA", out["best_per_strategy"])


class RankingTests(unittest.TestCase):
    def test_candidate_without_trades_goes_last(self):
        from unittest import mock
        import botko_engine.backtest.optimizer as opt
        rows = {"HMA:a": [{"pct": -2.0, "opened_ms": 1, "closed_ms": 2}], "HMA:b": []}
        cands = [{"id": k, "strategy": "HMA", "label": k, "settings": {}} for k in rows]

        def fake_replay(instrument, candles, strategy, *a, **kw):
            return {"all_trades": rows[strategy]}
        with mock.patch.object(opt, "candidates", lambda *a, **k: cands), \
                mock.patch.object(opt, "make_strategy", lambda c: (c["id"], None)), \
                mock.patch.object(opt, "replay", fake_replay):
            out = opt.optimize({"A-USDC": [["0"] * 8] * 400}, "30m")
        self.assertEqual([r["id"] for r in out["candidates"]], ["HMA:a", "HMA:b"])


if __name__ == "__main__":
    unittest.main()
