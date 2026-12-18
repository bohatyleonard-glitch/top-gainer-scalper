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
    UNIQUE(exchange, account_mode, order_id)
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
CREATE TABLE IF NOT EXISTS accounting_sync_queue (
    instrument TEXT NOT NULL,
    order_id TEXT NOT NULL,
    fills_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','ERROR','COMPLETE')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(instrument, order_id)
);
CREATE INDEX IF NOT EXISTS idx_accounting_sync_queue_status
    ON accounting_sync_queue(status, attempts, updated_at_ms);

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
CREATE TABLE IF NOT EXISTS strategy_state (
    strategy_name TEXT NOT NULL,
    asset TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(strategy_name, asset)
);
CREATE INDEX IF NOT EXISTS idx_strategy_state_updated ON strategy_state(updated_at_ms);
CREATE TABLE IF NOT EXISTS order_intents (
    client_order_id TEXT PRIMARY KEY,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL CHECK(exchange = 'OKX'),
    instrument TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    status TEXT NOT NULL CHECK(status IN ('PENDING','UNKNOWN','RESOLVED','REJECTED')),
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    order_id TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_order_intents_status ON order_intents(status, updated_at_ms);
CREATE TABLE IF NOT EXISTS order_reservations (
    client_order_id TEXT PRIMARY KEY,
    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
    exchange TEXT NOT NULL CHECK(exchange = 'OKX'),
    instrument TEXT NOT NULL,
    quote_amount TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ACTIVE','RELEASED')),
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_reservations_status
    ON order_reservations(status, updated_at_ms);
CREATE TABLE IF NOT EXISTS engine_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
"""

class SQLiteStore:
    def __init__(self, database_path: str):
        self.database_path = database_path
        Path(os.path.dirname(os.path.abspath(database_path))).mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Additive migrations for databases created by earlier Botko versions."""
        additions = {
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
        }
        for table, columns in additions.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, declaration in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")

        # OKX clOrdId values are not globally unique across historical orders:
        # the exchange permits reuse after an order is terminal. order_id
        # (ordId) is the authoritative unique identity; keep clOrdId as evidence.
        unique_client_id = False
        for index in conn.execute("PRAGMA index_list(orders)").fetchall():
            if not int(index[2]):
                continue
            columns = [row[2] for row in conn.execute(
                f"PRAGMA index_info('{index[1]}')"
            ).fetchall()]
            if columns == ["exchange", "account_mode", "client_order_id"]:
                unique_client_id = True
                break
        if unique_client_id:
            with conn:
                conn.execute("""
                    CREATE TABLE orders_rebuilt (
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
                        UNIQUE(exchange, account_mode, order_id)
                    )
                """)
                conn.execute("""
                    INSERT INTO orders_rebuilt
                    (id,account_mode,exchange,instrument,order_id,client_order_id,side,status,
                     created_at_ms,updated_at_ms,acc_fill_sz,avg_px,fee,fee_currency,last_synced_at_ms)
                    SELECT id,account_mode,exchange,instrument,order_id,client_order_id,side,status,
                           created_at_ms,updated_at_ms,acc_fill_sz,avg_px,fee,fee_currency,last_synced_at_ms
                    FROM orders
                """)
                conn.execute("DROP TABLE orders")
                conn.execute("ALTER TABLE orders_rebuilt RENAME TO orders")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_orders_client_order_id
            ON orders(exchange, account_mode, client_order_id)
        """)

    def connect(self):
        conn = sqlite3.connect(self.database_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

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


    def enqueue_accounting_orders(self, grouped_fills: dict, updated_at_ms: int) -> int:
        """Persist discovered order/fill groups so reconciliation can resume after restarts."""
        inserted = 0
        with closing(self.connect()) as conn:
            with conn:
                for (instrument, order_id), fills in grouped_fills.items():
                    cursor = conn.execute(
                        """INSERT INTO accounting_sync_queue
                        (instrument, order_id, fills_json, status, attempts, last_error, updated_at_ms)
                        VALUES (?, ?, ?, 'PENDING', 0, '', ?)
                        ON CONFLICT(instrument, order_id) DO UPDATE SET
                          fills_json=excluded.fills_json, updated_at_ms=excluded.updated_at_ms
                        WHERE accounting_sync_queue.status != 'COMPLETE'""",
                        (str(instrument), str(order_id), json.dumps(fills, separators=(",", ":"), default=str),
                         int(updated_at_ms)),
                    )
                    inserted += int(cursor.rowcount == 1)
        return inserted

    def list_accounting_orders(self, limit: int = 100) -> list[dict]:
        """Return the next bounded batch, retrying failed rows before untouched work."""
        if not 1 <= int(limit) <= 1000:
            raise ValueError("accounting order batch limit must be between 1 and 1000")
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT instrument, order_id, fills_json, status, attempts, last_error
                FROM accounting_sync_queue WHERE status IN ('PENDING','ERROR')
                ORDER BY CASE status WHEN 'ERROR' THEN 0 ELSE 1 END ASC,
                         attempts ASC, updated_at_ms ASC, instrument ASC, order_id ASC LIMIT ?""",
                (int(limit),),
            ).fetchall()
        result = []
        for row in rows:
            try:
                fills = json.loads(row["fills_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                fills = []
            result.append({"instrument": row["instrument"], "order_id": row["order_id"],
                           "fills": fills if isinstance(fills, list) else [],
                           "status": row["status"], "attempts": int(row["attempts"]),
                           "last_error": row["last_error"]})
        return result

    def mark_accounting_order_complete(self, instrument: str, order_id: str, updated_at_ms: int) -> None:
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """UPDATE accounting_sync_queue SET status='COMPLETE', attempts=attempts+1,
                    last_error='', updated_at_ms=? WHERE instrument=? AND order_id=?""",
                    (int(updated_at_ms), str(instrument), str(order_id)),
                )

    def mark_accounting_order_failed(self, instrument: str, order_id: str, error: str, updated_at_ms: int) -> None:
        safe_error = str(error or "Unknown reconciliation error")[:500]
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """UPDATE accounting_sync_queue SET status='ERROR', attempts=attempts+1,
                    last_error=?, updated_at_ms=? WHERE instrument=? AND order_id=?""",
                    (safe_error, int(updated_at_ms), str(instrument), str(order_id)),
                )

    def accounting_order_queue_summary(self) -> dict:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM accounting_sync_queue GROUP BY status"
            ).fetchall()
        counts = {str(row["status"]): int(row["n"]) for row in rows}
        return {"total": sum(counts.values()), "completed": counts.get("COMPLETE", 0),
                "pending": counts.get("PENDING", 0), "failed": counts.get("ERROR", 0)}

    def accounting_order_queue_failures(self, limit: int = 10) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT instrument, order_id, attempts, last_error FROM accounting_sync_queue
                WHERE status='ERROR' ORDER BY updated_at_ms DESC LIMIT ?""",
                (max(1, min(int(limit), 50)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_strategy_state(self, strategy_name: str, asset: str, state: dict, updated_at_ms: int | None = None) -> None:
        """Persist non-position strategy gates; open positions are rebuilt from tagged fills."""
        import time
        stamp = int(updated_at_ms or time.time() * 1000)
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """INSERT INTO strategy_state(strategy_name, asset, state_json, updated_at_ms)
                    VALUES(?,?,?,?) ON CONFLICT(strategy_name, asset) DO UPDATE SET
                    state_json=excluded.state_json, updated_at_ms=excluded.updated_at_ms""",
                    (str(strategy_name), str(asset).upper(), json.dumps(state, sort_keys=True), stamp),
                )

    def load_strategy_states(self, strategy_name: str) -> dict[str, dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                "SELECT asset, state_json FROM strategy_state WHERE strategy_name=?",
                (str(strategy_name),),
            ).fetchall()
        result: dict[str, dict] = {}
        for row in rows:
            try:
                value = json.loads(row["state_json"])
                if isinstance(value, dict):
                    result[str(row["asset"]).upper()] = value
            except (TypeError, ValueError, json.JSONDecodeError):
                # A corrupt strategy-state row is ignored; accounting fills remain authoritative.
                continue
        return result

    def list_strategy_fill_balances(self, client_id_prefix: str = "BKS") -> dict[str, str]:
        """Return net base balances from strategy-owned fills only.

        Strategy-generated orders must use the dedicated BKS clOrdId prefix.
        Manual Botko orders (BKO) and external OKX trades are deliberately excluded.
        """
        from decimal import Decimal, InvalidOperation
        prefix = str(client_id_prefix).upper()
        if not prefix or len(prefix) > 8:
            raise ValueError("Invalid strategy client-order prefix")
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT instrument, side, net_base_qty FROM fills
                WHERE exchange='OKX' AND account_mode='DEMO' AND UPPER(client_order_id) LIKE ?
                ORDER BY timestamp_ms, trade_id""",
                (prefix + "%",),
            ).fetchall()
        balances: dict[str, Decimal] = {}
        for row in rows:
            instrument = str(row["instrument"]).upper()
            try:
                quantity = Decimal(str(row["net_base_qty"] or "0"))
            except (InvalidOperation, TypeError, ValueError):
                raise ValueError(f"Invalid strategy fill quantity for {instrument}")
            if not quantity.is_finite() or quantity < 0:
                raise ValueError(f"Invalid strategy fill quantity for {instrument}")
            side = str(row["side"]).lower()
            if side == "buy":
                balances[instrument] = balances.get(instrument, Decimal("0")) + quantity
            elif side == "sell":
                balances[instrument] = balances.get(instrument, Decimal("0")) - quantity
            else:
                raise ValueError(f"Invalid strategy fill side for {instrument}")
        return {instrument: format(qty, "f") for instrument, qty in balances.items() if qty > 0}

    def list_botko_position_balances(self) -> dict[str, str]:
        """Aggregate remaining base quantity from Botko-owned BKO manual and BKS strategy fills."""
        from decimal import Decimal, InvalidOperation
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT instrument, side, net_base_qty FROM fills
                WHERE exchange='OKX' AND account_mode='DEMO'
                  AND (UPPER(client_order_id) LIKE 'BKO%' OR UPPER(client_order_id) LIKE 'BKS%')
                ORDER BY timestamp_ms, trade_id"""
            ).fetchall()
        balances: dict[str, Decimal] = {}
        for row in rows:
            instrument = str(row["instrument"]).upper()
            try:
                quantity = Decimal(str(row["net_base_qty"] or "0"))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid Botko fill quantity for {instrument}") from exc
            if not quantity.is_finite() or quantity < 0:
                raise ValueError(f"Invalid Botko fill quantity for {instrument}")
            side = str(row["side"]).lower()
            if side == "buy":
                balances[instrument] = balances.get(instrument, Decimal("0")) + quantity
            elif side == "sell":
                balances[instrument] = balances.get(instrument, Decimal("0")) - quantity
            else:
                raise ValueError(f"Invalid Botko fill side for {instrument}")
        return {instrument: format(quantity, "f") for instrument, quantity in balances.items() if quantity > 0}

    def list_botko_fills(self, limit: int | None = None) -> list[dict]:
        """Botko-owned (BKO manual / BKS strategy) DEMO fills, newest first when limited."""
        query = """SELECT * FROM fills WHERE exchange='OKX' AND account_mode='DEMO'
                   AND (UPPER(client_order_id) LIKE 'BKO%' OR UPPER(client_order_id) LIKE 'BKS%')"""
        params: list = []
        if limit is not None:
            query += " ORDER BY timestamp_ms DESC, CAST(trade_id AS INTEGER) DESC LIMIT ?"
            params.append(max(1, min(int(limit), 500)))
        else:
            query += " ORDER BY timestamp_ms ASC, CAST(trade_id AS INTEGER) ASC"
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]

    def get_fills_for_order(self, instrument: str, order_id: str) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM fills WHERE exchange='OKX' AND account_mode='DEMO' AND instrument=? AND order_id=? ORDER BY timestamp_ms, trade_id",
                (instrument, order_id),
            ).fetchall()
            return [dict(row) for row in rows]


    def list_accounting_discovery_fills(self) -> list[dict]:
        """Return original OKX fill-history rows retained in the resumable queue.

        Completed queue entries are intentionally included: this is the audit
        copy of discovery data, not the set of normalized tax-ledger fills.
        """
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT instrument, order_id, fills_json, status, attempts, last_error
                FROM accounting_sync_queue
                ORDER BY instrument ASC, order_id ASC"""
            ).fetchall()
        result: list[dict] = []
        for queue_row in rows:
            try:
                raw_fills = json.loads(queue_row["fills_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                raw_fills = []
            if not isinstance(raw_fills, list):
                raw_fills = []
            for raw in raw_fills:
                if not isinstance(raw, dict):
                    continue
                item = dict(raw)
                item["_botko_instrument"] = str(queue_row["instrument"])
                item["_botko_order_id"] = str(queue_row["order_id"])
                item["_botko_queue_status"] = str(queue_row["status"])
                item["_botko_queue_attempts"] = int(queue_row["attempts"])
                if queue_row["last_error"]:
                    item["_botko_queue_last_error"] = str(queue_row["last_error"])
                result.append(item)
        return result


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
        # OKX trade IDs are numeric strings. Use a numeric tie-breaker when
        # multiple fills share the same millisecond; lexical order ("10" < "2")
        # can otherwise replay a SELL before its earlier BUY.
        query += " ORDER BY timestamp_ms ASC, CAST(trade_id AS INTEGER) ASC, trade_id ASC"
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

    def get_engine_settings(self) -> dict[str, str]:
        with closing(self.connect()) as conn:
            rows = conn.execute("SELECT setting_key, setting_value FROM engine_settings").fetchall()
        return {str(row["setting_key"]): str(row["setting_value"]) for row in rows}

    def save_engine_settings(self, settings: dict[str, str], updated_at_ms: int) -> None:
        """Atomically persist validated non-secret DEMO risk limits."""
        with closing(self.connect()) as conn:
            with conn:
                for key, value in settings.items():
                    conn.execute(
                        """INSERT INTO engine_settings(setting_key, setting_value, updated_at_ms)
                        VALUES(?,?,?) ON CONFLICT(setting_key) DO UPDATE SET
                        setting_value=excluded.setting_value, updated_at_ms=excluded.updated_at_ms""",
                        (str(key), str(value), int(updated_at_ms)),
                    )

    def create_buy_order_intent_with_reservation(
        self, *, client_order_id: str, instrument: str, quote_amount: str,
        market_prices: dict[str, str], created_at_ms: int, dust_value_usdc: str = "0",
    ) -> None:
        """Atomically rebuild Botko exposure, validate reservations, and persist a BUY intent."""
        from decimal import Decimal, InvalidOperation

        def amount(value, field):
            try:
                result = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError(f"Neplatná hodnota {field}.") from exc
            if not result.is_finite() or result < 0:
                raise ValueError(f"Neplatná hodnota {field}.")
            return result

        proposed = amount(quote_amount, "quote_amount")
        dust_value = amount(dust_value_usdc, "dust_value_usdc")
        pair = str(instrument).upper()
        prices = {str(key).upper(): amount(value, f"{key}.price")
                  for key, value in (market_prices or {}).items()}
        if proposed <= 0 or not pair.endswith("-USDC"):
            raise ValueError("BUY rezervácia vyžaduje kladnú hodnotu a SPOT pár USDC.")

        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT setting_key, setting_value FROM engine_settings"
                ).fetchall()
                settings = {str(row["setting_key"]): str(row["setting_value"]) for row in rows}
                required = ("capital_usdc", "max_order_usdc", "max_position_usdc",
                            "max_exposure_usdc", "max_open_positions")
                if any(key not in settings for key in required):
                    raise ValueError("Rizikové limity nie sú kompletne uložené; BUY je zablokovaný.")
                capital = amount(settings["capital_usdc"], "capital_usdc")
                max_order = amount(settings["max_order_usdc"], "max_order_usdc")
                max_position = amount(settings["max_position_usdc"], "max_position_usdc")
                max_exposure = amount(settings["max_exposure_usdc"], "max_exposure_usdc")
                try:
                    max_positions = int(settings["max_open_positions"])
                except (TypeError, ValueError) as exc:
                    raise ValueError("Neplatný limit otvorených pozícií.") from exc
                if (not 1 <= max_positions <= 50 or max_order <= 0
                        or max_order > max_position or max_position > max_exposure
                        or max_exposure > capital):
                    raise ValueError("Uložené portfóliové limity porušujú bezpečnostné vzťahy.")
                if proposed > max_order:
                    raise ValueError(f"BUY prekročí limit jednej objednávky {max_order} USDC.")

                # Rebuild current Botko-owned balances inside the same write
                # transaction. This closes the race between a fill being saved
                # and its reservation being released after reconciliation.
                fill_rows = conn.execute(
                    """SELECT instrument, side, net_base_qty FROM fills
                    WHERE exchange='OKX' AND account_mode='DEMO'
                      AND (UPPER(client_order_id) LIKE 'BKO%' OR UPPER(client_order_id) LIKE 'BKS%')
                    """
                ).fetchall()
                balances = {}
                for row in fill_rows:
                    name = str(row["instrument"]).upper()
                    quantity = amount(row["net_base_qty"] or "0", "net_base_qty")
                    side = str(row["side"]).lower()
                    if side == "buy":
                        balances[name] = balances.get(name, Decimal("0")) + quantity
                    elif side == "sell":
                        balances[name] = balances.get(name, Decimal("0")) - quantity
                    else:
                        raise ValueError(f"Neplatná strana Botko fillu pre {name}.")
                open_balances = {name: qty for name, qty in balances.items() if qty > 0}
                if any(qty < 0 for qty in balances.values()):
                    raise ValueError("Botko fill ledger obsahuje zápornú pozíciu; BUY je zablokovaný.")

                position_values = {}
                for name, quantity in open_balances.items():
                    price = prices.get(name)
                    if price is None or price <= 0:
                        raise ValueError(f"Chýba aktuálna cena Botko pozície {name}; BUY je zablokovaný.")
                    position_values[name] = quantity * price
                current_total = sum(position_values.values(), Decimal("0"))
                current_position = position_values.get(pair, Decimal("0"))

                reservations = conn.execute(
                    """SELECT instrument, quote_amount FROM order_reservations
                    WHERE account_mode='DEMO' AND exchange='OKX' AND status='ACTIVE'"""
                ).fetchall()
                reserved_total = Decimal("0")
                reserved_by_pair = {}
                reserved_pairs = set()
                for row in reservations:
                    value = amount(row["quote_amount"], "reserved_quote_amount")
                    reserved_total += value
                    name = str(row["instrument"]).upper()
                    reserved_by_pair[name] = reserved_by_pair.get(name, Decimal("0")) + value
                    reserved_pairs.add(name)

                if current_position + reserved_by_pair.get(pair, Decimal("0")) + proposed > max_position:
                    raise ValueError("BUY prekročí limit jednej pozície po započítaní čakajúcich rezervácií.")
                counted_open = {name for name, value in position_values.items() if value >= dust_value}
                active_pairs = counted_open | reserved_pairs | {pair}
                if len(active_pairs) > max_positions:
                    raise ValueError("BUY prekročí maximálny počet pozícií po započítaní rezervácií.")
                if current_total + reserved_total + proposed > max_exposure:
                    raise ValueError("BUY prekročí celkovú expozíciu po započítaní čakajúcich rezervácií.")
                if current_total + reserved_total + proposed > capital:
                    raise ValueError("BUY prekročí pridelený kapitál po započítaní čakajúcich rezervácií.")

                conn.execute(
                    """INSERT INTO order_intents
                    (client_order_id,account_mode,exchange,instrument,side,status,created_at_ms,updated_at_ms)
                    VALUES(?, 'DEMO', 'OKX', ?, 'buy', 'PENDING', ?, ?)""",
                    (client_order_id, pair, int(created_at_ms), int(created_at_ms)),
                )
                conn.execute(
                    """INSERT INTO order_reservations
                    (client_order_id,account_mode,exchange,instrument,quote_amount,status,created_at_ms,updated_at_ms)
                    VALUES(?, 'DEMO', 'OKX', ?, ?, 'ACTIVE', ?, ?)""",
                    (client_order_id, pair, format(proposed, "f"), int(created_at_ms), int(created_at_ms)),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def active_order_reservations(self) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """SELECT client_order_id, instrument, quote_amount, created_at_ms
                FROM order_reservations WHERE account_mode='DEMO' AND exchange='OKX'
                  AND status='ACTIVE' ORDER BY created_at_ms, client_order_id"""
            ).fetchall()
        return [dict(row) for row in rows]

    def runtime_storage_diagnostics(self) -> dict:
        """Read-only health summary for the persistent SQLite runtime state."""
        from decimal import Decimal

        database_exists = os.path.isfile(self.database_path)
        database_size = os.path.getsize(self.database_path) if database_exists else 0
        wal_path = self.database_path + "-wal"
        wal_size = os.path.getsize(wal_path) if os.path.isfile(wal_path) else 0
        with closing(self.connect()) as conn:
            integrity_rows = conn.execute("PRAGMA quick_check").fetchall()
            integrity = [str(row[0]) for row in integrity_rows]
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
            reservations = conn.execute(
                """SELECT instrument, quote_amount FROM order_reservations
                WHERE account_mode='DEMO' AND exchange='OKX' AND status='ACTIVE'
                ORDER BY instrument"""
            ).fetchall()
            unresolved = conn.execute(
                """SELECT status, COUNT(*) AS count FROM order_intents
                WHERE account_mode='DEMO' AND exchange='OKX' AND status IN ('PENDING','UNKNOWN')
                GROUP BY status ORDER BY status"""
            ).fetchall()
            settings_rows = conn.execute(
                """SELECT setting_key, setting_value FROM engine_settings
                WHERE setting_key IN ('capital_usdc','max_order_usdc','max_position_usdc',
                                      'max_exposure_usdc','max_open_positions')
                ORDER BY setting_key"""
            ).fetchall()

        reserved_by_instrument: dict[str, Decimal] = {}
        for row in reservations:
            instrument = str(row["instrument"]).upper()
            reserved_by_instrument[instrument] = (
                reserved_by_instrument.get(instrument, Decimal("0"))
                + Decimal(str(row["quote_amount"]))
            )
        unresolved_counts = {str(row["status"]): int(row["count"]) for row in unresolved}
        return {
            "database": {
                "path": self.database_path,
                "exists": database_exists,
                "size_bytes": database_size,
                "wal_size_bytes": wal_size,
                "total_size_bytes": database_size + wal_size,
                "integrity_check": "ok" if integrity == ["ok"] else integrity,
                "journal_mode": journal_mode,
            },
            "active_reservations": {
                "count": len(reservations),
                "total_quote_usdc": format(sum(reserved_by_instrument.values(), Decimal("0")), "f"),
                "by_instrument_usdc": {
                    key: format(value, "f") for key, value in sorted(reserved_by_instrument.items())
                },
            },
            "unresolved_order_intents": {
                "pending": unresolved_counts.get("PENDING", 0),
                "unknown": unresolved_counts.get("UNKNOWN", 0),
                "total": sum(unresolved_counts.values()),
            },
            "risk_settings": {str(row["setting_key"]): str(row["setting_value"]) for row in settings_rows},
        }

    def create_order_intent(self, *, client_order_id: str, instrument: str, side: str, created_at_ms: int) -> None:
        """Persist a DEMO order intent before POST so unknown outcomes survive restarts."""
        with closing(self.connect()) as conn:
            with conn:
                conn.execute(
                    """INSERT INTO order_intents
                    (client_order_id,account_mode,exchange,instrument,side,status,created_at_ms,updated_at_ms)
                    VALUES(?, 'DEMO', 'OKX', ?, ?, 'PENDING', ?, ?)""",
                    (client_order_id, instrument, side.lower(), int(created_at_ms), int(created_at_ms)),
                )

    def update_order_intent(self, client_order_id: str, *, status: str, updated_at_ms: int,
                             order_id: str = "", error_code: str = "") -> None:
        allowed = {"PENDING", "UNKNOWN", "RESOLVED", "REJECTED"}
        if status not in allowed:
            raise ValueError("Invalid order intent status")
        with closing(self.connect()) as conn:
            with conn:
                cursor = conn.execute(
                    """UPDATE order_intents SET status=?, updated_at_ms=?, order_id=?, error_code=?
                    WHERE client_order_id=? AND account_mode='DEMO' AND exchange='OKX'""",
                    (status, int(updated_at_ms), str(order_id), str(error_code), client_order_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Unknown DEMO order intent")
                if status in {"RESOLVED", "REJECTED"}:
                    conn.execute(
                        """UPDATE order_reservations SET status='RELEASED', updated_at_ms=?
                        WHERE client_order_id=? AND account_mode='DEMO' AND exchange='OKX'""",
                        (int(updated_at_ms), client_order_id),
                    )

    def get_unresolved_order_intent(self) -> dict | None:
        """Return the oldest ambiguous order; never permit a new POST until it is reconciled."""
        with closing(self.connect()) as conn:
            row = conn.execute(
                """SELECT * FROM order_intents
                WHERE account_mode='DEMO' AND exchange='OKX' AND status IN ('PENDING','UNKNOWN')
                ORDER BY created_at_ms LIMIT 1"""
            ).fetchone()
            return dict(row) if row else None

    def get_order_intent(self, client_order_id: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT * FROM order_intents WHERE client_order_id=? AND account_mode='DEMO' AND exchange='OKX'",
                (client_order_id,),
            ).fetchone()
            return dict(row) if row else None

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
