import unittest
from decimal import Decimal

from botko_engine.core.decision import DecisionEngine
from botko_engine.positions import PositionManager
from botko_engine.risk import RiskLimits, RiskManager


class FakeStore:
    def __init__(self, fills=None):
        self.fills = fills or []

    def list_fills(self):
        return list(self.fills)


class FakeStrategy:
    def __init__(self, signal="BUY"):
        self.signal = signal

    def evaluate(self, instrument, timeframe):
        return {"signal": self.signal, "price": "100", "block_reason": ""}


def fill(side, quantity, price):
    return {
        "instrument": "BTC-USDC", "side": side, "quantity": str(quantity),
        "price": str(price), "fee": "0", "fee_currency": "USDC",
        "net_base_qty": str(quantity), "rebate": "0", "rebate_currency": "",
    }


class DecisionEngineTests(unittest.TestCase):
    def setUp(self):
        self.risk = RiskManager(RiskLimits(
            max_order_usdc=Decimal("100"), max_position_usdc=Decimal("200"),
            max_total_exposure_usdc=Decimal("300"), max_open_positions=4,
            risk_per_trade_pct=Decimal("1"), usdc_reserve_pct=Decimal("1"),
        ))
        self.account = {"mode": "DEMO", "available_usdc": "1000", "equity_usdc": "10000", "total_exposure_usdc": "0", "open_positions": 0}
        self.market = {"valid": True, "price": "100", "stop_price": "99"}
        self.rules = {"lotSz": "0.001", "minSz": "0.001", "minNotional": "1"}

    def engine(self, signal="BUY", fills=None):
        return DecisionEngine(FakeStrategy(signal), PositionManager(FakeStore(fills)), self.risk)

    def evaluate(self, engine, **kwargs):
        args = dict(instrument="BTC-USDC", timeframe="15m", account=self.account,
                    market=self.market, exchange_rules=self.rules)
        args.update(kwargs)
        return engine.evaluate(**args)

    def test_buy_is_risk_approved_but_never_executable(self):
        result = self.evaluate(self.engine())
        self.assertTrue(result.approved)
        self.assertFalse(result.executable)
        self.assertEqual(result.signal, "BUY")
        self.assertIn("DISABLED", result.reason)

    def test_buy_blocked_when_ledger_already_has_position(self):
        result = self.evaluate(self.engine(fills=[fill("buy", "0.1", "100")]))
        self.assertFalse(result.approved)
        self.assertIn("position already exists", result.reason)

    def test_buy_blocked_by_risk_manager(self):
        result = self.evaluate(self.engine(), account={
            "mode": "DEMO", "available_usdc": "0", "equity_usdc": "10000", "total_exposure_usdc": "0", "open_positions": 0})
        self.assertFalse(result.approved)
        self.assertFalse(result.executable)
        self.assertIsNotNone(result.risk)

    def test_sell_without_position_is_blocked(self):
        result = self.evaluate(self.engine("SELL"))
        self.assertFalse(result.approved)
        self.assertIn("no reconciled open position", result.reason)

    def test_sell_with_position_is_preview_only(self):
        result = self.evaluate(self.engine("SELL", [fill("buy", "0.1", "100")]))
        self.assertFalse(result.approved)
        self.assertFalse(result.executable)
        self.assertIn("exit lifecycle", result.reason)

    def test_non_demo_account_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "DEMO"):
            self.evaluate(self.engine(), account={
                "mode": "LIVE", "available_usdc": "1000", "equity_usdc": "10000"})

    def test_unvalidated_market_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "Market snapshot"):
            self.evaluate(self.engine(), market={"valid": False, "price": "100"})

    def test_invalid_price_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "market price"):
            self.evaluate(self.engine(), market={"valid": True, "price": "NaN", "stop_price": "99"})


if __name__ == "__main__":
    unittest.main()
