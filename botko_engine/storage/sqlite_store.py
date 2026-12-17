"""Transactional SQLite persistence for orders, fills and audit events."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL,
    instrument TEXT NOT NULL,
    order_id TEXT NOT NULL,
    client_order_id TEXT NOT NULL DEFAULT '',
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    status TEXT NOT NULL,
    created_at_ms INTEGER,
    updated_at_ms INTEGER,
    acc_fill_sz TEXT NOT NULL DEFAULT '0',
    avg_px TEXT NOT NULL DEFAULT '0',
    fee TEXT NOT NULL DEFAULT '0',
    fee_currency TEXT NOT NULL DEFAULT '',
    last_synced_at_ms INTEGER,
    UNIQUE(exchange, account_mode, order_id),
    UNIQUE(exchange, account_mode, client_order_id)
);

CREATE TABLE IF NOT EXISTS order_intents (
    client_order_id TEXT PRIMARY KEY,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL CHECK(exchange = 'OKX'),
    instrument TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    requested_size TEXT NOT NULL,
    limit_price TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'PREPARED','UNKNOWN','ACKNOWLEDGED_PENDING_ACCOUNTING','RECONCILED','REJECTED'
    )),
    order_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'MANUAL' CHECK(source IN ('MANUAL','STRATEGY')),
    strategy_id TEXT NOT NULL DEFAULT '',
    signal_candle_ts TEXT NOT NULL DEFAULT '',
    signal_id TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_intents_status ON order_intents(status, created_at_ms);
CREATE TABLE IF NOT EXISTS strategy_order_events (
    client_order_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK(event_type IN ('BUY','SELL')),
    strategy_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    fill_timestamp_ms INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY(client_order_id,event_type)
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL,
    instrument TEXT NOT NULL,
    order_id TEXT NOT NULL,
    client_order_id TEXT NOT NULL DEFAULT '',
    trade_id TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    quantity TEXT NOT NULL,
    price TEXT NOT NULL,
    fee TEXT NOT NULL,
    fee_currency TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    base_currency TEXT NOT NULL DEFAULT '',
    quote_currency TEXT NOT NULL DEFAULT 'USDC',
    net_base_qty TEXT NOT NULL DEFAULT '0',
    rebate TEXT NOT NULL DEFAULT '0',
    rebate_currency TEXT NOT NULL DEFAULT '',
    UNIQUE(exchange, account_mode, instrument, trade_id)
);
CREATE TABLE IF NOT EXISTS accounting_events (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    UNIQUE(event_type, reference_id)
);
CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(exchange, account_mode, instrument, order_id);
CREATE INDEX IF NOT EXISTS idx_fills_timestamp ON fills(timestamp_ms);
CREATE TABLE IF NOT EXISTS strategy_configs (
    strategy_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS movements (
    id INTEGER PRIMARY KEY,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL,
    movement_id TEXT NOT NULL,
    movement_type TEXT NOT NULL,
    asset TEXT NOT NULL,
    amount TEXT NOT NULL,
    fee TEXT NOT NULL DEFAULT '0',
    fee_asset TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    transaction_id TEXT NOT NULL DEFAULT '',
    okx_type TEXT NOT NULL DEFAULT '',
    related_id TEXT NOT NULL DEFAULT '',
    timestamp_ms INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'OKX_ACCOUNT_HISTORY',
    UNIQUE(exchange, account_mode, movement_id)
);
CREATE INDEX IF NOT EXISTS idx_movements_timestamp ON movements(timestamp_ms);

CREATE TABLE IF NOT EXISTS exit_states (
    strategy_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL CHECK(exchange = 'OKX'),
    entry_price TEXT NOT NULL,
    peak_price TEXT NOT NULL,
    active_stop_price TEXT NOT NULL,
    break_even_activated INTEGER NOT NULL DEFAULT 0,
    trailing_activated INTEGER NOT NULL DEFAULT 0,
    last_candle_ts INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    exit_pending INTEGER NOT NULL DEFAULT 0,
    exit_reason TEXT NOT NULL DEFAULT '',
    exit_attempts INTEGER NOT NULL DEFAULT 0,
    last_exit_attempt_ms INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(strategy_id, instrument)
);

CREATE TABLE IF NOT EXISTS strategy_runtime_state (
    strategy_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    last_trade_time REAL NOT NULL DEFAULT 0,
    last_buy_candle TEXT NOT NULL DEFAULT '',
    last_sell_candle TEXT NOT NULL DEFAULT '',
    awaiting_fresh_buy INTEGER NOT NULL DEFAULT 0,
    rsi_was_below_buy INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(strategy_id, instrument),
    CHECK(instrument LIKE '%-USDC')
);

"""

class SQLiteStore:
    def __init__(self, database_path: str):
        self.database_path = database_path
        Path(os.path.dirname(os.path.abspath(database_path))).mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
            # A strategy signal may create at most one durable order intent,
            # even after its previous intent reaches a terminal state.
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_signal_intent
                   ON order_intents(strategy_id, instrument, signal_id)
                   WHERE source='STRATEGY' AND signal_id <> ''"""
            )

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Additive migrations for databases created by earlier Botko versions."""
        # Old instrument-only states have no strategy attribution: archive, never guess.
        exit_columns = {row["name"] for row in conn.execute("PRAGMA table_info(exit_states)")}
        if exit_columns and "strategy_id" not in exit_columns:
            legacy = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_exit_states_v1'").fetchone()
            if legacy:
                raise RuntimeError("Legacy exit-state archive already exists; manual migration required")
            conn.execute("ALTER TABLE exit_states RENAME TO legacy_exit_states_v1")
            conn.execute("""CREATE TABLE exit_states (
                strategy_id TEXT NOT NULL, instrument TEXT NOT NULL,
                account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
                exchange TEXT NOT NULL CHECK(exchange = 'OKX'),
                entry_price TEXT NOT NULL, peak_price TEXT NOT NULL, active_stop_price TEXT NOT NULL,
                break_even_activated INTEGER NOT NULL DEFAULT 0,
                trailing_activated INTEGER NOT NULL DEFAULT 0,
                last_candle_ts INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL,
                exit_pending INTEGER NOT NULL DEFAULT 0, exit_reason TEXT NOT NULL DEFAULT '',
                exit_attempts INTEGER NOT NULL DEFAULT 0, last_exit_attempt_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(strategy_id, instrument)
            )""")
        additions = {
            "order_intents": {
                "source": "TEXT NOT NULL DEFAULT 'MANUAL'",
                "strategy_id": "TEXT NOT NULL DEFAULT ''",
                "signal_candle_ts": "TEXT NOT NULL DEFAULT ''",
                "signal_id": "TEXT NOT NULL DEFAULT ''",
            },
            "orders": {
                "acc_fill_sz": "TEXT NOT NULL DEFAULT '0'",
                "avg_px": "TEXT NOT NULL DEFAULT '0'",
                "fee": "TEXT NOT NULL DEFAULT '0'",
                "fee_currency": "TEXT NOT NULL DEFAULT ''",
                "last_synced_at_ms": "INTEGER",
            },
            "fills": {
                "base_currency": "TEXT NOT NULL DEFAULT ''",
                "quote_currency": "TEXT NOT NULL DEFAULT 'USDC'",
                "net_base_qty": "TEXT NOT NULL DEFAULT '0'",
                "rebate": "TEXT NOT NULL DEFAULT '0'",
                "rebate_currency": "TEXT NOT NULL DEFAULT ''",
            },
            "exit_states": {
                "exit_pending": "INTEGER NOT NULL DEFAULT 0",
                "exit_reason": "TEXT NOT NULL DEFAULT ''",
                "exit_attempts": "INTEGER NOT NULL DEFAULT 0",
                "last_exit_attempt_ms": "INTEGER NOT NULL DEFAULT 0",
            },
        }
        for table, columns in additions.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, declaration in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")

    def connect(self):
        conn = sqlite3.connect(self.database_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def get_strategy_config(self, strategy_id: str) -> dict | None:
        """Load a persisted strategy configuration, or return None if unset."""
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT config_json FROM strategy_configs WHERE strategy_id=?",
                (strategy_id,),
            ).fetchone()
            if row is None:
                return None
            try:
                value = json.loads(row["config_json"])
            except (TypeError, json.JSONDecodeError):
                return None
            return value if isinstance(value, dict) else None

    def save_strategy_config(self, strategy_id: str, config: dict, updated_at_ms: int) -> None:
        """Atomically persist one strategy's validated configuration."""
        payload = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """INSERT INTO strategy_configs(strategy_id,config_json,updated_at_ms)
                    VALUES(?,?,?)
                    ON CONFLICT(strategy_id) DO UPDATE SET
                      config_json=excluded.config_json,
                      updated_at_ms=excluded.updated_at_ms""",
                    (strategy_id, payload, int(updated_at_ms)),
                )

    def create_order_intent(self, intent: dict) -> None:
        """Durably record an order request before any exchange POST is attempted."""
        from decimal import Decimal, InvalidOperation
        instrument = str(intent.get("instrument") or "").upper()
        client_id = str(intent.get("client_order_id") or "")
        side = str(intent.get("side") or "").lower()
        parts = instrument.split("-")
        if len(parts) != 2 or not parts[0] or parts[1] != "USDC":
            raise ValueError("Only USDC-quoted SPOT order intents are allowed")
        if not all(part.replace("_", "").isalnum() for part in parts):
            raise ValueError("Invalid SPOT instrument identifier")
        if not client_id or len(client_id) > 32 or side not in {"buy", "sell"}:
            raise ValueError("Invalid order intent identity or side")
        try:
            requested_size = Decimal(str(intent["requested_size"]))
            limit_price = Decimal(str(intent["limit_price"]))
        except (InvalidOperation, KeyError, TypeError, ValueError):
            raise ValueError("Order intent size and price must be valid decimals")
        if not requested_size.is_finite() or requested_size <= 0:
            raise ValueError("Order intent size must be positive and finite")
        if not limit_price.is_finite() or limit_price <= 0:
            raise ValueError("Order intent limit price must be positive and finite")
        source = str(intent.get("source") or "MANUAL").upper()
        strategy_id = str(intent.get("strategy_id") or "").strip()
        signal_candle_ts = str(intent.get("signal_candle_ts") or "").strip()
        signal_id = str(intent.get("signal_id") or "").strip()
        if source not in {"MANUAL", "STRATEGY"}:
            raise ValueError("Invalid order intent source")
        if source == "STRATEGY":
            if not strategy_id or not signal_candle_ts or not signal_id:
                raise ValueError(
                    "Strategy order intents require strategy_id, signal_candle_ts and signal_id"
                )
            if len(strategy_id) > 64 or not all(ch.isalnum() or ch in "_-" for ch in strategy_id):
                raise ValueError("Invalid strategy_id")
            if len(signal_candle_ts) > 64 or len(signal_id) > 128:
                raise ValueError("Strategy signal metadata is too long")
        elif strategy_id or signal_candle_ts or signal_id:
            raise ValueError("Manual order intents cannot carry strategy signal metadata")
        created = int(intent["created_at_ms"])
        if created <= 0:
            raise ValueError("Order intent timestamp must be positive")
        with closing(self.connect()) as conn:
            # Serialize the global unresolved-intent check with intent creation.
            # BEGIN IMMEDIATE prevents two processes from both passing the check.
            conn.execute("BEGIN IMMEDIATE")
            try:
                unresolved = conn.execute(
                    """SELECT client_order_id FROM order_intents
                       WHERE status IN ('PREPARED','UNKNOWN','ACKNOWLEDGED_PENDING_ACCOUNTING')
                       LIMIT 1"""
                ).fetchone()
                if unresolved is not None:
                    raise RuntimeError(
                        "Cannot create another order intent while "
                        f"{unresolved['client_order_id']} is unresolved"
                    )
                conn.execute(
                    """INSERT INTO order_intents
                    (client_order_id,account_mode,exchange,instrument,side,requested_size,
                     limit_price,status,source,strategy_id,signal_candle_ts,signal_id,
                     created_at_ms,updated_at_ms)
                    VALUES (?, 'DEMO','OKX',?,?,?,?, 'PREPARED',?,?,?,?,?,?)""",
                    (client_id, instrument, side, str(intent["requested_size"]),
                     str(intent["limit_price"]), source, strategy_id, signal_candle_ts,
                     signal_id, created, created),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def update_order_intent(self, client_order_id: str, *, status: str,
                            order_id: str = "", error: str = "", updated_at_ms: int) -> None:
        allowed = {"PREPARED", "UNKNOWN", "ACKNOWLEDGED_PENDING_ACCOUNTING",
                   "RECONCILED", "REJECTED"}
        if status not in allowed:
            raise ValueError("Invalid order intent status")
        transitions = {
            "PREPARED": {"PREPARED", "UNKNOWN", "ACKNOWLEDGED_PENDING_ACCOUNTING", "REJECTED"},
            "UNKNOWN": {"UNKNOWN", "ACKNOWLEDGED_PENDING_ACCOUNTING"},
            "ACKNOWLEDGED_PENDING_ACCOUNTING": {"ACKNOWLEDGED_PENDING_ACCOUNTING", "RECONCILED"},
            "RECONCILED": {"RECONCILED"},
            "REJECTED": {"REJECTED"},
        }
        with closing(self.connect()) as conn:
            with conn:
                current = conn.execute(
                    "SELECT status,order_id,updated_at_ms FROM order_intents WHERE client_order_id=?",
                    (client_order_id,),
                ).fetchone()
                if current is None:
                    raise ValueError("Order intent does not exist")
                if status not in transitions.get(current["status"], set()):
                    raise ValueError(
                        f"Invalid order intent transition: {current['status']} -> {status}"
                    )
                timestamp = int(updated_at_ms)
                if timestamp < int(current["updated_at_ms"]):
                    raise ValueError("Order intent update timestamp cannot move backwards")
                effective_order_id = str(order_id or current["order_id"] or "")
                if current["order_id"] and order_id and str(order_id) != current["order_id"]:
                    raise ValueError("Order intent ordId cannot be changed once assigned")
                if status in {"ACKNOWLEDGED_PENDING_ACCOUNTING", "RECONCILED"} and not effective_order_id:
                    raise ValueError("Acknowledged order intent requires an OKX ordId")
                conn.execute(
                    """UPDATE order_intents SET status=?,order_id=?,error=?,updated_at_ms=?
                       WHERE client_order_id=?""",
                    (status, effective_order_id, str(error or "")[:500],
                     timestamp, client_order_id),
                )

    def get_order_intent(self, client_order_id: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT * FROM order_intents WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def apply_strategy_order_fill(
        self, client_order_id: str, *, event_type: str, fill_timestamp_ms: int
    ) -> bool:
        """Idempotently project a confirmed strategy-owned fill into runtime state."""
        kind = str(event_type or "").upper()
        fill_ts = int(fill_timestamp_ms)
        if kind not in {"BUY", "SELL"} or fill_ts <= 0:
            raise ValueError("Invalid confirmed strategy fill event")
        import time
        now_ms = max(int(time.time() * 1000), fill_ts)
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                intent = conn.execute(
                    "SELECT * FROM order_intents WHERE client_order_id=?",
                    (client_order_id,),
                ).fetchone()
                if intent is None or intent["source"] != "STRATEGY" or not intent["strategy_id"]:
                    conn.rollback()
                    return False
                expected_side = "buy" if kind == "BUY" else "sell"
                if intent["side"] != expected_side:
                    raise ValueError("Confirmed fill side does not match strategy order intent")
                if not str(intent["instrument"]).endswith("-USDC"):
                    raise ValueError("Strategy fill instrument is outside the USDC SPOT allowlist")
                event = conn.execute(
                    "SELECT fill_timestamp_ms FROM strategy_order_events WHERE client_order_id=? AND event_type=?",
                    (client_order_id, kind),
                ).fetchone()
                if event is not None and fill_ts <= int(event["fill_timestamp_ms"]):
                    conn.commit()
                    return True
                effective_ts = fill_ts
                state = conn.execute(
                    "SELECT * FROM strategy_runtime_state WHERE strategy_id=? AND instrument=?",
                    (intent["strategy_id"], intent["instrument"]),
                ).fetchone()
                previous = dict(state) if state else {}
                last_trade_time = max(float(previous.get("last_trade_time", 0.0)), effective_ts / 1000.0)
                last_buy = str(previous.get("last_buy_candle") or "")
                last_sell = str(previous.get("last_sell_candle") or "")
                awaiting = bool(previous.get("awaiting_fresh_buy", 0))
                below = bool(previous.get("rsi_was_below_buy", 0))
                if kind == "BUY":
                    last_buy = str(intent["signal_candle_ts"])
                else:
                    last_sell = str(intent["signal_candle_ts"])
                    awaiting = True
                    below = False
                updated = max(now_ms, int(previous.get("updated_at_ms", 0)) + 1)
                conn.execute(
                    """INSERT INTO strategy_runtime_state
                       (strategy_id,instrument,last_trade_time,last_buy_candle,last_sell_candle,
                        awaiting_fresh_buy,rsi_was_below_buy,updated_at_ms)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(strategy_id,instrument) DO UPDATE SET
                         last_trade_time=excluded.last_trade_time,
                         last_buy_candle=excluded.last_buy_candle,
                         last_sell_candle=excluded.last_sell_candle,
                         awaiting_fresh_buy=excluded.awaiting_fresh_buy,
                         rsi_was_below_buy=excluded.rsi_was_below_buy,
                         updated_at_ms=excluded.updated_at_ms""",
                    (intent["strategy_id"], intent["instrument"], last_trade_time,
                     last_buy, last_sell, int(awaiting), int(below), updated),
                )
                conn.execute(
                    """INSERT INTO strategy_order_events
                       (client_order_id,event_type,strategy_id,instrument,fill_timestamp_ms,created_at_ms)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(client_order_id,event_type) DO UPDATE SET
                         fill_timestamp_ms=MAX(strategy_order_events.fill_timestamp_ms,excluded.fill_timestamp_ms),
                         created_at_ms=MAX(strategy_order_events.created_at_ms,excluded.created_at_ms)""",
                    (client_order_id, kind, intent["strategy_id"], intent["instrument"],
                     effective_ts, now_ms),
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def list_unresolved_order_intents(self) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT * FROM order_intents
                   WHERE status IN ('PREPARED','UNKNOWN','ACKNOWLEDGED_PENDING_ACCOUNTING')
                   ORDER BY created_at_ms ASC"""
            ).fetchall()
            return [dict(row) for row in rows]

    def has_unresolved_order_intents(self) -> bool:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """SELECT 1 FROM order_intents
                   WHERE status IN ('PREPARED','UNKNOWN','ACKNOWLEDGED_PENDING_ACCOUNTING')
                   LIMIT 1"""
            ).fetchone()
            return row is not None

    def upsert_order(self, order: dict) -> None:
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """INSERT INTO orders
                    (account_mode,exchange,instrument,order_id,client_order_id,side,status,
                     created_at_ms,updated_at_ms,acc_fill_sz,avg_px,fee,fee_currency,last_synced_at_ms)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(exchange,account_mode,order_id) DO UPDATE SET
                      client_order_id=excluded.client_order_id, status=excluded.status,
                      updated_at_ms=excluded.updated_at_ms, acc_fill_sz=excluded.acc_fill_sz,
                      avg_px=excluded.avg_px, fee=excluded.fee, fee_currency=excluded.fee_currency,
                      last_synced_at_ms=excluded.last_synced_at_ms""",
                    (order["account_mode"], order["exchange"], order["instrument"], order["order_id"],
                     order.get("client_order_id", ""), order["side"], order["status"],
                     order.get("created_at_ms"), order.get("updated_at_ms"), str(order.get("acc_fill_sz", "0")),
                     str(order.get("avg_px", "0")), str(order.get("fee", "0")),
                     order.get("fee_currency", ""), order.get("last_synced_at_ms")),
                )

    def insert_fill(self, fill) -> bool:
        with closing(self.connect()) as conn:
            with conn:
                cursor = conn.execute(
                    """INSERT OR IGNORE INTO fills
                    (account_mode,exchange,instrument,order_id,client_order_id,trade_id,side,
                     quantity,price,fee,fee_currency,timestamp_ms,base_currency,quote_currency,net_base_qty,rebate,rebate_currency)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (fill.account_mode, fill.exchange, fill.instrument, fill.order_id, fill.client_order_id,
                     fill.trade_id, fill.side, str(fill.quantity), str(fill.price), str(fill.fee),
                     fill.fee_currency, fill.timestamp_ms, fill.base_currency, fill.quote_currency,
                     str(fill.net_base_qty if fill.net_base_qty is not None else fill.quantity),
                     str(fill.rebate), fill.rebate_currency),
                )
                return cursor.rowcount == 1

    def record_event(self, event_type: str, reference_id: str, payload: dict, created_at_ms: int) -> bool:
        with closing(self.connect()) as conn:
            with conn:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO accounting_events(event_type,reference_id,payload_json,created_at_ms) VALUES(?,?,?,?)",
                    (event_type, reference_id, json.dumps(payload, sort_keys=True, default=str), created_at_ms),
                )
                return cursor.rowcount == 1


    def persist_reconciled_order(self, order: dict, fills: list, event: dict, created_at_ms: int) -> int:
        """Persist order snapshot, all unique fills and audit event atomically."""
        inserted = 0
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """INSERT INTO orders
                    (account_mode,exchange,instrument,order_id,client_order_id,side,status,
                     created_at_ms,updated_at_ms,acc_fill_sz,avg_px,fee,fee_currency,last_synced_at_ms)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(exchange,account_mode,order_id) DO UPDATE SET
                      client_order_id=excluded.client_order_id, status=excluded.status,
                      updated_at_ms=excluded.updated_at_ms, acc_fill_sz=excluded.acc_fill_sz,
                      avg_px=excluded.avg_px, fee=excluded.fee, fee_currency=excluded.fee_currency,
                      last_synced_at_ms=excluded.last_synced_at_ms""",
                    (order["account_mode"], order["exchange"], order["instrument"], order["order_id"],
                     order.get("client_order_id", ""), order["side"], order["status"],
                     order.get("created_at_ms"), order.get("updated_at_ms"), str(order.get("acc_fill_sz", "0")),
                     str(order.get("avg_px", "0")), str(order.get("fee", "0")),
                     order.get("fee_currency", ""), order.get("last_synced_at_ms")),
                )
                for fill in fills:
                    cursor = conn.execute(
                        """INSERT OR IGNORE INTO fills
                        (account_mode,exchange,instrument,order_id,client_order_id,trade_id,side,
                         quantity,price,fee,fee_currency,timestamp_ms,base_currency,quote_currency,
                         net_base_qty,rebate,rebate_currency)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (fill.account_mode, fill.exchange, fill.instrument, fill.order_id,
                         fill.client_order_id, fill.trade_id, fill.side, str(fill.quantity),
                         str(fill.price), str(fill.fee), fill.fee_currency, fill.timestamp_ms,
                         fill.base_currency, fill.quote_currency,
                         str(fill.net_base_qty if fill.net_base_qty is not None else fill.quantity),
                         str(fill.rebate), fill.rebate_currency),
                    )
                    inserted += int(cursor.rowcount == 1)
                conn.execute(
                    "INSERT OR IGNORE INTO accounting_events(event_type,reference_id,payload_json,created_at_ms) VALUES(?,?,?,?)",
                    (event["event_type"], event["reference_id"],
                     json.dumps(event["payload"], sort_keys=True, default=str), created_at_ms),
                )
        return inserted

    def get_fills_for_order(self, instrument: str, order_id: str) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM fills WHERE exchange='OKX' AND account_mode='DEMO' AND instrument=? AND order_id=? ORDER BY timestamp_ms, trade_id",
                (instrument, order_id),
            ).fetchall()
            return [dict(row) for row in rows]


    def list_fills(self, start_ms: int | None = None, end_ms: int | None = None) -> list[dict]:
        """Return persisted execution fills in chronological order."""
        query = "SELECT * FROM fills WHERE 1=1"
        params: list = []
        if start_ms is not None:
            query += " AND timestamp_ms >= ?"
            params.append(int(start_ms))
        if end_ms is not None:
            query += " AND timestamp_ms < ?"
            params.append(int(end_ms))
        query += " ORDER BY timestamp_ms ASC, trade_id ASC"
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]


    def list_strategy_fills(self, strategy_id: str, instrument: str | None = None) -> list[dict]:
        """Return confirmed fills attributed to one strategy-owned order-intent stream."""
        key = str(strategy_id or "").strip()
        if not key:
            raise ValueError("Strategy ID is required")
        query = """SELECT f.* FROM fills f
                   JOIN order_intents i ON i.client_order_id=f.client_order_id
                   WHERE i.source='STRATEGY' AND i.strategy_id=?"""
        params: list = [key]
        if instrument is not None:
            pair = str(instrument or "").strip().upper()
            if not pair.endswith("-USDC") or pair.count("-") != 1:
                raise ValueError("Only USDC-quoted SPOT instruments are supported")
            query += " AND f.instrument=?"
            params.append(pair)
        query += " ORDER BY f.timestamp_ms ASC, f.trade_id ASC"
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]


    def persist_movements(self, rows: list[dict]) -> int:
        inserted = 0
        with closing(self.connect()) as conn:
            with conn:
                for row in rows:
                    cursor = conn.execute(
                        """INSERT OR IGNORE INTO movements
                        (account_mode,exchange,movement_id,movement_type,asset,amount,fee,fee_asset,status,
                         transaction_id,okx_type,related_id,timestamp_ms,source)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("DEMO", "OKX", row["movement_id"], row["movement_type"], row["asset"],
                         str(row["amount"]), str(row.get("fee", "0")), row.get("fee_asset", ""),
                         row.get("status", ""), row.get("transaction_id", ""), row.get("okx_type", ""),
                         row.get("related_id", ""), int(row["timestamp_ms"]), row.get("source", "OKX_ACCOUNT_HISTORY")),
                    )
                    inserted += cursor.rowcount == 1
        return inserted

    def list_movements(self, start_ms: int | None = None, end_ms: int | None = None) -> list[dict]:
        query = "SELECT * FROM movements WHERE 1=1"
        params: list = []
        if start_ms is not None:
            query += " AND timestamp_ms >= ?"
            params.append(int(start_ms))
        if end_ms is not None:
            query += " AND timestamp_ms < ?"
            params.append(int(end_ms))
        query += " ORDER BY timestamp_ms ASC, movement_id ASC"
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]


    def save_exit_state(self, state, updated_at_ms: int) -> None:
        """Persist protective state under its strategy and instrument."""
        strategy_id = str(getattr(state, "strategy_id", "") or "").strip()
        instrument = str(state.instrument or "").strip().upper()
        if not strategy_id:
            raise ValueError("Exit state strategy_id is required")
        if not instrument.endswith("-USDC") or instrument.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT exit states can be persisted")
        if int(state.last_candle_ts) <= 0 or int(updated_at_ms) <= 0:
            raise ValueError("Exit state timestamps must be positive")
        with closing(self.connect()) as conn:
            with conn:
                cursor = conn.execute(
                    """INSERT INTO exit_states
                    (strategy_id,instrument,account_mode,exchange,entry_price,peak_price,active_stop_price,
                     break_even_activated,trailing_activated,last_candle_ts,updated_at_ms,exit_pending,exit_reason,
                     exit_attempts,last_exit_attempt_ms)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(strategy_id,instrument) DO UPDATE SET
                      account_mode=excluded.account_mode, exchange=excluded.exchange,
                      entry_price=excluded.entry_price, peak_price=excluded.peak_price,
                      active_stop_price=excluded.active_stop_price,
                      break_even_activated=excluded.break_even_activated,
                      trailing_activated=excluded.trailing_activated,
                      last_candle_ts=excluded.last_candle_ts, updated_at_ms=excluded.updated_at_ms,
                      exit_pending=excluded.exit_pending, exit_reason=excluded.exit_reason,
                      exit_attempts=excluded.exit_attempts,
                      last_exit_attempt_ms=excluded.last_exit_attempt_ms
                    WHERE excluded.last_candle_ts > exit_states.last_candle_ts
                       OR (excluded.last_candle_ts = exit_states.last_candle_ts
                           AND excluded.exit_pending = 1 AND exit_states.exit_pending = 0)
                       OR (excluded.last_candle_ts = exit_states.last_candle_ts
                           AND excluded.exit_pending = 1 AND exit_states.exit_pending = 1
                           AND excluded.exit_attempts > exit_states.exit_attempts)""",
                    (strategy_id,instrument,"DEMO","OKX",str(state.entry_price),str(state.peak_price),
                     str(state.active_stop_price),int(bool(state.break_even_activated)),
                     int(bool(state.trailing_activated)),int(state.last_candle_ts),int(updated_at_ms),
                     int(bool(state.exit_pending)),str(state.exit_reason),
                     int(getattr(state, "exit_attempts", 0)),int(getattr(state, "last_exit_attempt_ms", 0))),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Exit state candle timestamp must advance monotonically")

    def get_exit_state(self, strategy_id: str, instrument: str | None = None) -> dict | None:
        """Load a single strategy's protective state."""
        if instrument is None:
            instrument, strategy_id = strategy_id, "__legacy__"
        key=str(strategy_id or "").strip()
        pair=str(instrument or "").strip().upper()
        if not key:
            raise ValueError("Exit state strategy_id is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT exit states can be loaded")
        with closing(self.connect()) as conn:
            row=conn.execute(
                """SELECT strategy_id,instrument,entry_price,peak_price,active_stop_price,
                          break_even_activated,trailing_activated,last_candle_ts,updated_at_ms,exit_pending,exit_reason,
                          exit_attempts,last_exit_attempt_ms
                   FROM exit_states WHERE strategy_id=? AND instrument=?
                     AND account_mode='DEMO' AND exchange='OKX'""",(key,pair)
            ).fetchone()
            return dict(row) if row is not None else None

    def delete_exit_state(self, strategy_id: str, instrument: str | None = None) -> bool:
        """Delete only the named strategy's state after its position is reconciled flat."""
        if instrument is None:
            instrument, strategy_id = strategy_id, "__legacy__"
        key=str(strategy_id or "").strip()
        pair=str(instrument or "").strip().upper()
        if not key:
            raise ValueError("Exit state strategy_id is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT exit states can be deleted")
        with closing(self.connect()) as conn:
            with conn:
                cur=conn.execute(
                    "DELETE FROM exit_states WHERE strategy_id=? AND instrument=? AND account_mode='DEMO' AND exchange='OKX'",
                    (key,pair)
                )
                return cur.rowcount == 1


    def load_strategy_runtime_state(self, strategy_id: str) -> dict[str, dict]:
        """Load persisted per-instrument strategy cooldown and re-entry state."""
        key = str(strategy_id or "").strip()
        if not key:
            raise ValueError("Strategy ID is required")
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT instrument,last_trade_time,last_buy_candle,last_sell_candle,
                          awaiting_fresh_buy,rsi_was_below_buy,updated_at_ms
                   FROM strategy_runtime_state WHERE strategy_id=?""",
                (key,),
            ).fetchall()
            return {row["instrument"]: dict(row) for row in rows}

    def save_strategy_runtime_state(
        self, strategy_id: str, instrument: str, state: dict, updated_at_ms: int
    ) -> None:
        """Atomically persist strategy runtime state for one USDC SPOT instrument."""
        import math
        key = str(strategy_id or "").strip()
        pair = str(instrument or "").strip().upper()
        if not key:
            raise ValueError("Strategy ID is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT strategy state can be persisted")
        last_trade_time = float(state.get("last_trade_time", 0.0))
        timestamp = int(updated_at_ms)
        if not math.isfinite(last_trade_time) or last_trade_time < 0 or timestamp <= 0:
            raise ValueError("Strategy runtime timestamps must be finite and non-negative")
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """INSERT INTO strategy_runtime_state
                       (strategy_id,instrument,last_trade_time,last_buy_candle,last_sell_candle,
                        awaiting_fresh_buy,rsi_was_below_buy,updated_at_ms)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(strategy_id,instrument) DO UPDATE SET
                         last_trade_time=excluded.last_trade_time,
                         last_buy_candle=excluded.last_buy_candle,
                         last_sell_candle=excluded.last_sell_candle,
                         awaiting_fresh_buy=excluded.awaiting_fresh_buy,
                         rsi_was_below_buy=excluded.rsi_was_below_buy,
                         updated_at_ms=excluded.updated_at_ms
                       WHERE excluded.updated_at_ms >= strategy_runtime_state.updated_at_ms""",
                    (key, pair, last_trade_time,
                     str(state.get("last_buy_candle") or ""),
                     str(state.get("last_sell_candle") or ""),
                     int(bool(state.get("awaiting_fresh_buy", False))),
                     int(bool(state.get("rsi_was_below_buy", False))), timestamp),
                )
