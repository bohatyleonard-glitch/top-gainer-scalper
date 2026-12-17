import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from botko_engine.exit_manager import ExitState
from botko_engine.storage.sqlite_store import SQLiteStore


class ExitStateStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(str(Path(self.temp.name) / "botko.sqlite3"))

    def tearDown(self):
        self.temp.cleanup()

    def state(self, instrument="BTC-USDC", ts=123456, strategy_id="__legacy__"):
        return ExitState(
            instrument=instrument,
            entry_price=Decimal("100"),
            peak_price=Decimal("101"),
            active_stop_price=Decimal("100.6465"),
            break_even_activated=True,
            trailing_activated=True,
            last_candle_ts=ts,
            exit_pending=True,
            exit_reason="Test protective exit",
            strategy_id=strategy_id,
        )

    def test_saves_and_reloads_exit_state(self):
        self.store.save_exit_state(self.state(), updated_at_ms=123500)
        loaded = self.store.get_exit_state("BTC-USDC")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["entry_price"], "100")
        self.assertEqual(loaded["peak_price"], "101")
        self.assertEqual(loaded["active_stop_price"], "100.6465")
        self.assertEqual(loaded["break_even_activated"], 1)
        self.assertEqual(loaded["trailing_activated"], 1)
        self.assertEqual(loaded["last_candle_ts"], 123456)
        self.assertEqual(loaded["exit_pending"], 1)
        self.assertEqual(loaded["exit_reason"], "Test protective exit")

    def test_exit_states_are_independent_per_strategy_for_same_pair(self):
        apex = self.state(ts=123456, strategy_id="apex_612_rsi")
        fib = self.state(ts=123456, strategy_id="fib_breakout")
        self.store.save_exit_state(apex, updated_at_ms=123500)
        self.store.save_exit_state(fib, updated_at_ms=123500)

        self.assertEqual(
            self.store.get_exit_state("apex_612_rsi", "BTC-USDC")["strategy_id"],
            "apex_612_rsi",
        )
        self.assertEqual(
            self.store.get_exit_state("fib_breakout", "BTC-USDC")["strategy_id"],
            "fib_breakout",
        )
        self.assertTrue(self.store.delete_exit_state("apex_612_rsi", "BTC-USDC"))
        self.assertIsNone(self.store.get_exit_state("apex_612_rsi", "BTC-USDC"))
        self.assertIsNotNone(self.store.get_exit_state("fib_breakout", "BTC-USDC"))

    def test_upsert_replaces_older_state(self):
        self.store.save_exit_state(self.state(ts=123456), updated_at_ms=123500)
        self.store.save_exit_state(self.state(ts=123999), updated_at_ms=124000)
        loaded = self.store.get_exit_state("BTC-USDC")
        self.assertEqual(loaded["last_candle_ts"], 123999)

    def test_delete_state_after_reconciled_close(self):
        self.store.save_exit_state(self.state(), updated_at_ms=123500)
        self.assertTrue(self.store.delete_exit_state("BTC-USDC"))
        self.assertIsNone(self.store.get_exit_state("BTC-USDC"))
        self.assertFalse(self.store.delete_exit_state("BTC-USDC"))


    def test_round_trip_restores_exit_state_dataclass(self):
        state = self.state()
        self.store.save_exit_state(state, updated_at_ms=123500)
        restored = ExitState.from_record(self.store.get_exit_state("BTC-USDC"))
        self.assertEqual(restored, state)

    def test_same_exit_candle_can_persist_a_new_retry_attempt(self):
        state = self.state(ts=123456, strategy_id="apex_612_rsi")
        self.store.save_exit_state(state, updated_at_ms=123500)
        attempted = ExitState(
            instrument=state.instrument,
            entry_price=state.entry_price,
            peak_price=state.peak_price,
            active_stop_price=state.active_stop_price,
            break_even_activated=state.break_even_activated,
            trailing_activated=state.trailing_activated,
            last_candle_ts=state.last_candle_ts,
            exit_pending=True,
            exit_reason=state.exit_reason,
            strategy_id=state.strategy_id,
            exit_attempts=1,
            last_exit_attempt_ms=124000,
        )
        self.store.save_exit_state(attempted, updated_at_ms=124000)
        loaded = self.store.get_exit_state("apex_612_rsi", "BTC-USDC")
        self.assertEqual(loaded["last_candle_ts"], 123456)
        self.assertEqual(loaded["exit_attempts"], 1)
        self.assertEqual(loaded["last_exit_attempt_ms"], 124000)

    def test_rejects_stale_exit_state_update(self):
        self.store.save_exit_state(self.state(ts=123456), updated_at_ms=123500)
        with self.assertRaisesRegex(ValueError, "advance monotonically"):
            self.store.save_exit_state(self.state(ts=123400), updated_at_ms=123600)


    def test_migrates_existing_exit_state_table(self):
        old_path = Path(self.temp.name) / "old.sqlite3"
        with sqlite3.connect(old_path) as conn:
            conn.execute("""
                CREATE TABLE exit_states (
                    instrument TEXT PRIMARY KEY,
                    account_mode TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    entry_price TEXT NOT NULL,
                    peak_price TEXT NOT NULL,
                    active_stop_price TEXT NOT NULL,
                    break_even_activated INTEGER NOT NULL DEFAULT 0,
                    trailing_activated INTEGER NOT NULL DEFAULT 0,
                    last_candle_ts INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO exit_states VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("BTC-USDC","DEMO","OKX","100","101","97.45",0,0,123456,123500),
            )
        migrated = SQLiteStore(str(old_path))
        with sqlite3.connect(old_path) as conn:
            archived = conn.execute(
                "SELECT instrument,entry_price FROM legacy_exit_states_v1"
            ).fetchone()
            self.assertEqual(archived, ("BTC-USDC","100"))
        migrated.save_exit_state(self.state(), updated_at_ms=123500)
        loaded = migrated.get_exit_state("BTC-USDC")
        self.assertEqual(loaded["exit_pending"], 1)
        self.assertEqual(loaded["exit_reason"], "Test protective exit")

    def test_rejects_non_usdc_instrument(self):
        with self.assertRaisesRegex(ValueError, "USDC"):
            self.store.save_exit_state(self.state("BTC-USDT"), updated_at_ms=123500)


if __name__ == "__main__":
    unittest.main()
