import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from botko_engine.accounting.service import AccountingService
from botko_engine.core.models import ExecutionFill
from botko_engine.storage.sqlite_store import SQLiteStore


class MonthlyArchiveRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_archive_dir = os.environ.get("BOTKO_TAX_ARCHIVE_DIR")
        self.archive_dir = Path(self.tmp.name) / "archives"
        os.environ["BOTKO_TAX_ARCHIVE_DIR"] = str(self.archive_dir)
        self.addCleanup(self.restore_archive_env)
        self.store = SQLiteStore(str(Path(self.tmp.name) / "botko.sqlite3"))
        self.service = AccountingService(None, self.store)
        fill = ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="order-1", client_order_id="BKO_TEST1", trade_id="trade-1",
            side="buy", quantity=Decimal("0.01"), price=Decimal("100"),
            fee=Decimal("-0.01"), fee_currency="USDC", timestamp_ms=1760000000000,
            base_currency="BTC", quote_currency="USDC", net_base_qty=Decimal("0.01"),
        )
        self.store.persist_reconciled_order(
            {"account_mode":"DEMO","exchange":"OKX","instrument":"BTC-USDC",
             "order_id":"order-1","client_order_id":"BKO_TEST1","side":"buy",
             "status":"filled","acc_fill_sz":"0.01","avg_px":"100"},
            [fill],
            {"event_type":"ORDER_RECONCILED","reference_id":"order-1","payload":{}},
            1760000000000,
        )
        self.store.persist_movements([{
            "movement_id":"dep-1","movement_type":"DEPOSIT","asset":"USDC",
            "amount":"50","fee":"0","fee_asset":"USDC","status":"2",
            "transaction_id":"tx-1","okx_type":"0","related_id":"",
            "timestamp_ms":1760000000000,
        }])

    def restore_archive_env(self):
        if self.old_archive_dir is None:
            os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
        else:
            os.environ["BOTKO_TAX_ARCHIVE_DIR"] = self.old_archive_dir

    def test_rebuild_creates_trade_and_movement_archives_from_sqlite(self):
        result = self.service.rebuild_monthly_archives()

        self.assertEqual(result, {"tax_months": 1, "movement_months": 1})
        trade_path = self.archive_dir / "BOTKO_OKX_2025-10.csv"
        movement_path = self.archive_dir / "BOTKO_MOVEMENTS_2025-10.csv"
        self.assertTrue(trade_path.is_file())
        self.assertTrue(movement_path.is_file())
        self.assertEqual(trade_path.read_text(encoding="utf-8").replace("\\r\\n", "\\n"), self.service.export_tax_csv("2025-10").replace("\\r\\n", "\\n"))
        self.assertEqual(movement_path.read_text(encoding="utf-8").replace("\\r\\n", "\\n"), self.service.export_movements_csv("2025-10").replace("\\r\\n", "\\n"))

    def test_missing_archive_is_recreated_when_downloaded(self):
        self.service.rebuild_monthly_archives()
        trade_path = self.archive_dir / "BOTKO_OKX_2025-10.csv"
        movement_path = self.archive_dir / "BOTKO_MOVEMENTS_2025-10.csv"
        trade_path.unlink()
        movement_path.unlink()

        trade_csv = self.service.read_tax_archive("2025-10")
        movement_csv = self.service.read_movement_archive("2025-10")

        self.assertTrue(trade_path.is_file())
        self.assertTrue(movement_path.is_file())
        self.assertIn("OKX_Trade_ID", trade_csv)
        self.assertIn("Movement ID", movement_csv)

    def test_archive_list_ignores_invalid_month_filenames(self):
        self.service.rebuild_monthly_archives()
        (self.archive_dir / "BOTKO_OKX_2025-99.csv").write_text("bad", encoding="utf-8")
        (self.archive_dir / "BOTKO_MOVEMENTS_2025-00.csv").write_text("bad", encoding="utf-8")

        self.assertEqual([x["month"] for x in self.service.list_tax_archives()], ["2025-10"])
        self.assertEqual([x["month"] for x in self.service.list_movement_archives()], ["2025-10"])

    def test_archive_month_validation_rejects_quarter_and_path_traversal(self):
        for value in ("2025-Q1", "../2025-10", "2025-13"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.service.read_tax_archive(value)


if __name__ == "__main__":
    unittest.main()
