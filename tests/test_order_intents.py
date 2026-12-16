import tempfile
import unittest

from botko_engine.storage.sqlite_store import SQLiteStore


class OrderIntentStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(self.temp.name + "/botko.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def intent(self, client_id="BKO123456789"):
        return {
            "client_order_id": client_id,
            "instrument": "BTC-USDC",
            "side": "buy",
            "requested_size": "0.001",
            "limit_price": "50000",
            "created_at_ms": 1000,
        }

    def test_intent_is_durable_and_blocks_submission_until_reconciled(self):
        self.store.create_order_intent(self.intent())
        self.assertTrue(self.store.has_unresolved_order_intents())
        loaded = self.store.get_order_intent("BKO123456789")
        self.assertEqual(loaded["status"], "PREPARED")
        self.assertEqual(loaded["instrument"], "BTC-USDC")

        restarted = SQLiteStore(self.store.database_path)
        self.assertTrue(restarted.has_unresolved_order_intents())
        restarted.update_order_intent(
            "BKO123456789", status="UNKNOWN", error="timeout", updated_at_ms=2000,
        )
        self.assertEqual(restarted.list_unresolved_order_intents()[0]["status"], "UNKNOWN")

        restarted.update_order_intent(
            "BKO123456789", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
            order_id="ord-1", updated_at_ms=2500,
        )
        restarted.update_order_intent(
            "BKO123456789", status="RECONCILED", order_id="ord-1", updated_at_ms=3000,
        )
        self.assertFalse(restarted.has_unresolved_order_intents())
        self.assertEqual(restarted.get_order_intent("BKO123456789")["order_id"], "ord-1")

    def test_intent_ids_are_unique(self):
        self.store.create_order_intent(self.intent())
        with self.assertRaises(Exception):
            self.store.create_order_intent(self.intent())


    def test_second_unresolved_intent_is_rejected_atomically(self):
        self.store.create_order_intent(self.intent("BKO-first"))
        with self.assertRaisesRegex(RuntimeError, "unresolved"):
            self.store.create_order_intent(self.intent("BKO-second"))
        self.assertEqual(
            [row["client_order_id"] for row in self.store.list_unresolved_order_intents()],
            ["BKO-first"],
        )


    def test_rejects_skipped_or_regressive_state_transitions(self):
        self.store.create_order_intent(self.intent())
        with self.assertRaisesRegex(ValueError, "transition"):
            self.store.update_order_intent(
                "BKO123456789", status="RECONCILED", order_id="ord-1", updated_at_ms=1500,
            )
        self.store.update_order_intent(
            "BKO123456789", status="UNKNOWN", error="timeout", updated_at_ms=2000,
        )
        self.store.update_order_intent(
            "BKO123456789", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
            order_id="ord-1", updated_at_ms=3000,
        )
        with self.assertRaisesRegex(ValueError, "transition"):
            self.store.update_order_intent(
                "BKO123456789", status="UNKNOWN", error="late timeout", updated_at_ms=4000,
            )

    def test_preserves_ord_id_and_rejects_ord_id_replacement(self):
        self.store.create_order_intent(self.intent())
        self.store.update_order_intent(
            "BKO123456789", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
            order_id="ord-1", updated_at_ms=2000,
        )
        with self.assertRaisesRegex(ValueError, "cannot be changed"):
            self.store.update_order_intent(
                "BKO123456789", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
                order_id="ord-2", updated_at_ms=3000,
            )
        self.store.update_order_intent(
            "BKO123456789", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
            error="temporary accounting error", updated_at_ms=3000,
        )
        self.assertEqual(self.store.get_order_intent("BKO123456789")["order_id"], "ord-1")


    def test_rejects_invalid_size_price_and_timestamp(self):
        for field, value in (
            ("requested_size", "0"),
            ("requested_size", "-1"),
            ("requested_size", "NaN"),
            ("limit_price", "Infinity"),
            ("limit_price", "0"),
            ("created_at_ms", 0),
        ):
            invalid = self.intent("BKO" + str(abs(hash((field, value))))[:12])
            invalid[field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    self.store.create_order_intent(invalid)

    def test_rejects_empty_base_instrument(self):
        invalid = self.intent()
        invalid["instrument"] = "-USDC"
        with self.assertRaisesRegex(ValueError, "USDC"):
            self.store.create_order_intent(invalid)

    def test_rejects_non_usdc_or_non_spot_intent(self):
        invalid = self.intent()
        invalid["instrument"] = "BTC-USDT"
        with self.assertRaisesRegex(ValueError, "USDC"):
            self.store.create_order_intent(invalid)

        invalid = self.intent("BKO123456790")
        invalid["instrument"] = "BTC-USDC-SWAP"
        with self.assertRaisesRegex(ValueError, "USDC"):
            self.store.create_order_intent(invalid)


    def test_strategy_intent_persists_signal_provenance(self):
        intent = self.intent("BKO-strategy-buy")
        intent.update({
            "source": "STRATEGY",
            "strategy_id": "apex_612_rsi",
            "signal_candle_ts": "1700000000000",
            "signal_id": "apex_612_rsi:BTC-USDC:1700000000000",
        })
        self.store.create_order_intent(intent)
        saved = self.store.get_order_intent("BKO-strategy-buy")
        self.assertEqual(saved["source"], "STRATEGY")
        self.assertEqual(saved["strategy_id"], "apex_612_rsi")
        self.assertEqual(saved["signal_candle_ts"], "1700000000000")
        self.assertEqual(saved["signal_id"], "apex_612_rsi:BTC-USDC:1700000000000")

    def test_legacy_order_intents_schema_migrates_with_manual_defaults(self):
        import os
        import sqlite3

        path = os.path.join(self.temp.name, "legacy.sqlite3")
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE order_intents (
            client_order_id TEXT PRIMARY KEY,
            account_mode TEXT NOT NULL,
            exchange TEXT NOT NULL,
            instrument TEXT NOT NULL,
            side TEXT NOT NULL,
            requested_size TEXT NOT NULL,
            limit_price TEXT NOT NULL,
            status TEXT NOT NULL,
            order_id TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )""")
        conn.execute(
            """INSERT INTO order_intents
               (client_order_id,account_mode,exchange,instrument,side,requested_size,
                limit_price,status,created_at_ms,updated_at_ms)
               VALUES ('BKO-legacy','DEMO','OKX','BTC-USDC','buy','0.001','50000',
                       'RECONCILED',1000,1000)"""
        )
        conn.commit()
        conn.close()

        migrated = SQLiteStore(path)
        intent = migrated.get_order_intent("BKO-legacy")
        self.assertEqual(intent["source"], "MANUAL")
        self.assertEqual(intent["strategy_id"], "")
        self.assertEqual(intent["signal_candle_ts"], "")
        self.assertEqual(intent["signal_id"], "")

    def test_strategy_signal_id_is_unique_even_after_terminal_intent(self):
        first = self.intent("BKO-signal-first")
        first.update({
            "source": "STRATEGY", "strategy_id": "apex_612_rsi",
            "signal_candle_ts": "1700000000000",
            "signal_id": "apex_612_rsi:BTC-USDC:1700000000000:BUY",
        })
        self.store.create_order_intent(first)
        self.store.update_order_intent(
            "BKO-signal-first", status="REJECTED", error="exchange rejected",
            updated_at_ms=2000,
        )

        duplicate = dict(first)
        duplicate["client_order_id"] = "BKO-signal-second"
        with self.assertRaisesRegex(Exception, "UNIQUE constraint failed"):
            self.store.create_order_intent(duplicate)

    def test_strategy_intent_requires_signal_id(self):
        intent = self.intent("BKO-missing-signal-id")
        intent.update({
            "source": "STRATEGY", "strategy_id": "apex_612_rsi",
            "signal_candle_ts": "1700000000000",
        })
        with self.assertRaisesRegex(ValueError, "signal_id"):
            self.store.create_order_intent(intent)

    def test_confirmed_buy_fill_updates_runtime_idempotently(self):
        intent = self.intent("BKO-strategy-buy")
        intent.update({
            "source": "STRATEGY", "strategy_id": "apex_612_rsi",
            "signal_candle_ts": "1700000000000",
            "signal_id": "apex_612_rsi:BTC-USDC:1700000000000:BUY",
        })
        self.store.create_order_intent(intent)
        self.assertTrue(self.store.apply_strategy_order_fill(
            "BKO-strategy-buy", event_type="BUY", fill_timestamp_ms=1700000001000,
        ))
        first = self.store.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
        self.assertEqual(first["last_buy_candle"], "1700000000000")
        self.assertEqual(first["last_trade_time"], 1700000001.0)
        self.assertFalse(first["awaiting_fresh_buy"])
        # A later partial fill advances the execution timestamp, but not the signal candle.
        self.assertTrue(self.store.apply_strategy_order_fill(
            "BKO-strategy-buy", event_type="BUY", fill_timestamp_ms=1700000001500,
        ))
        partial = self.store.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
        self.assertEqual(partial["last_trade_time"], 1700000001.5)
        self.assertEqual(partial["last_buy_candle"], "1700000000000")
        # Replaying that same partial fill is a true no-op.
        self.assertTrue(self.store.apply_strategy_order_fill(
            "BKO-strategy-buy", event_type="BUY", fill_timestamp_ms=1700000001500,
        ))
        second = self.store.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
        self.assertEqual(second["last_trade_time"], partial["last_trade_time"])
        self.assertEqual(second["updated_at_ms"], partial["updated_at_ms"])

    def test_confirmed_sell_fill_sets_fresh_buy_gate(self):
        self.store.save_strategy_runtime_state(
            "apex_612_rsi", "BTC-USDC",
            {"last_trade_time": 10, "last_buy_candle": "buy-candle",
             "awaiting_fresh_buy": False, "rsi_was_below_buy": True},
            1000,
        )
        intent = self.intent("BKO-strategy-sell")
        intent.update({
            "side": "sell", "source": "STRATEGY", "strategy_id": "apex_612_rsi",
            "signal_candle_ts": "1700000900000",
            "signal_id": "apex_612_rsi:BTC-USDC:1700000900000:SELL",
        })
        self.store.create_order_intent(intent)
        self.assertTrue(self.store.apply_strategy_order_fill(
            "BKO-strategy-sell", event_type="SELL", fill_timestamp_ms=1700000901000,
        ))
        state = self.store.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
        self.assertEqual(state["last_sell_candle"], "1700000900000")
        self.assertTrue(state["awaiting_fresh_buy"])
        self.assertFalse(state["rsi_was_below_buy"])
        self.assertEqual(state["last_trade_time"], 1700000901.0)

    def test_manual_intent_cannot_claim_strategy_metadata(self):
        intent = self.intent("BKO-manual-metadata")
        intent["strategy_id"] = "apex_612_rsi"
        with self.assertRaisesRegex(ValueError, "Manual order intents"):
            self.store.create_order_intent(intent)

    def test_two_store_instances_cannot_create_concurrent_unresolved_intents(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        second = SQLiteStore(self.store.database_path)
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def attempt(store, client_id):
            barrier.wait(timeout=5)
            try:
                store.create_order_intent(self.intent(client_id))
                result = "created"
            except RuntimeError as exc:
                result = "blocked" if "unresolved" in str(exc) else "unexpected"
            with lock:
                outcomes.append(result)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(attempt, self.store, "BKO-concurrent-A"),
                pool.submit(attempt, second, "BKO-concurrent-B"),
            ]
            for future in futures:
                future.result(timeout=10)

        self.assertCountEqual(outcomes, ["created", "blocked"])
        self.assertEqual(len(self.store.list_unresolved_order_intents()), 1)


if __name__ == "__main__":
    unittest.main()
