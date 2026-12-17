import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main


class ManualOrderGuardTests(unittest.TestCase):
    def payload(self, side):
        return main.OrderRequest(
            instrument="BTC-USDC", side=side, size="0.01", price="100",
            confirmation="BOTKO_DEMO_ORDER_CONFIRM",
        )

    def test_manual_buy_is_disabled_even_when_manual_order_gate_is_enabled(self):
        orders = Mock()
        manager = Mock()
        with patch.dict(os.environ, {"BOTKO_ORDER_EXECUTION_ENABLED": "1"}), patch.object(
            main, "_accounting_ready", return_value=True,
        ), patch.object(main, "_order_service", orders), patch.object(
            main, "_position_manager", manager,
        ):
            with self.assertRaises(main.HTTPException) as ctx:
                main.submit_demo_order(self.payload("buy"), _="test-user")
        self.assertEqual(ctx.exception.status_code, 423)
        orders.submit_limit_ioc.assert_not_called()

    def test_manual_sell_cannot_close_strategy_owned_position(self):
        orders = Mock()
        manager = Mock()
        manager.get_strategy_position.return_value = SimpleNamespace(
            is_open=True, quantity=Decimal("0.5"),
        )
        with patch.dict(os.environ, {"BOTKO_ORDER_EXECUTION_ENABLED": "1"}), patch.object(
            main, "_accounting_ready", return_value=True,
        ), patch.object(main, "_order_service", orders), patch.object(
            main, "_position_manager", manager,
        ):
            with self.assertRaises(main.HTTPException) as ctx:
                main.submit_demo_order(self.payload("sell"), _="test-user")
        self.assertEqual(ctx.exception.status_code, 423)
        orders.submit_limit_ioc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
