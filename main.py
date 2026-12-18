\
#!/usr/bin/env python3
"""Botko Engine DEMO application: monitor, accounting and guarded manual order module."""
from __future__ import annotations

import os
import asyncio
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import secrets

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE from .env without printing values."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_env_file(ROOT / ".env")

from botko_engine.config import ConfigurationError, Settings
from botko_engine.exchanges.okx_client import OKXClient
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.accounting.service import AccountingService
from botko_engine.orders.service import OrderService, OrderOutcomeUnknown
from botko_engine.strategy import Apex612Strategy, Apex612Settings
from botko_engine.positions import PositionManager
from botko_engine.positions.exit_manager import ExitManager
from botko_engine.trading.autotrader import (
    AutoTrader, AutoTraderConfig, ENABLE_CONFIRMATION as AUTOTRADER_CONFIRMATION, okx_bar,
)

_runtime_status: dict[str, Any] = {
    "engine_running": False, "last_cycle_ms": None, "last_error": None,
    "account_connected": False, "api_reachable": False, "pairs_count": None, "pairs": [],
    "usdc": None, "available_usdc": None, "latency_ms": None,
    "last_accounting_sync_ms": None, "accounting_error": None,
    "accounting_sync_state": "starting", "accounting_credentials_ready": False,
    "accounting_last_attempt_ms": None, "accounting_last_success_ms": None,
    "accounting_last_duration_ms": None, "accounting_last_stage": "startup",
    "accounting_pages_fetched": 0, "accounting_progress_updated_ms": None,
    "accounting_orders_pending": 0, "accounting_orders_failed": 0,
    "accounting_orders_processed_this_run": 0, "accounting_queue_failures": [],
    "account_error": None,
    "accounting_fills_seen": 0, "accounting_orders_seen": 0,
    "accounting_orders_reconciled": 0, "accounting_movements_seen": 0,
    "movements_inserted": 0,
    "accounting_movements_raw_deposits": 0, "accounting_movements_raw_withdrawals": 0,
    "accounting_movements_deposit_pages": 0, "accounting_movements_withdrawal_pages": 0,
    "accounting_movements_deposit_states": {}, "accounting_movements_withdrawal_states": {},
    "accounting_movements_deposits_eligible": 0, "accounting_movements_withdrawals_eligible": 0,
    "accounting_movements_deposits_in_window": 0, "accounting_movements_withdrawals_in_window": 0,
    "accounting_movements_window_start_ms": None, "accounting_movements_window_days": None,
    "accounting_movements_diagnostics_updated_ms": None,
    "fills_inserted": 0,
    "last_order_recovery_ms": None, "order_recovery_error": None,
    "unresolved_order": None, "archive_recovery_error": None,
    "autotrader_error": None,
}
_order_service: OrderService | None = None
_strategy: Apex612Strategy | None = None
_position_manager: PositionManager | None = None
_exit_manager: ExitManager | None = None
_autotrader: AutoTrader | None = None


def build_autotrader() -> AutoTrader | None:
    """Create the DEMO auto-trader. It stays idle until env flags AND the dashboard switch allow it."""
    if None in (_client, _store, _order_service, _strategy):
        return None
    try:
        return AutoTrader(
            okx=_client, store=_store, order_service=_order_service, strategy=_strategy,
            position_manager=PositionManager(_store, prefixes=("BKS",)),
            # Separate peak/stop state from the dashboard preview (which also sees BKO fills).
            exit_manager=ExitManager(_store, namespace="BOTKO_AUTOTRADER_EXIT_V1"),
            config=AutoTraderConfig.from_env(),
        )
    except Exception as exc:
        _runtime_status["autotrader_error"] = f"{type(exc).__name__}: {exc}"
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _order_service, _strategy, _position_manager, _exit_manager, _autotrader
    if _store is not None:
        _position_manager = PositionManager(_store)
        _exit_manager = ExitManager(_store)
    if _client is not None and _store is not None and _accounting_service is not None:
        max_order = Decimal(os.getenv("BOTKO_MAX_ORDER_USDC", "1000"))
        _order_service = OrderService(
            _client, _accounting_service, max_quote_per_order=max_order, state_store=_store,
            dust_value_usdc=Decimal(os.getenv("BOTKO_DUST_USDC", "1").strip() or "1"),
        )
    if _client is not None:
        try:
            strategy_settings = Apex612Settings(entry_mode=os.getenv("BOTKO_AUTO_ENTRY_MODE", "A").strip().upper() or "A")
            strategy_settings.validate()
        except ValueError as exc:
            _runtime_status["autotrader_error"] = str(exc)
            strategy_settings = Apex612Settings()
        # OKX bar names are case-sensitive (1H, not 1h); the strategy lower-cases timeframes.
        _strategy = Apex612Strategy(
            lambda inst, bar, limit: _client.get_candles(inst, okx_bar(bar), limit),
            strategy_settings, state_store=_store,
        )
    _autotrader = build_autotrader()
    task = asyncio.create_task(engine_monitor_loop())
    accounting_task = asyncio.create_task(accounting_reconciliation_loop())
    order_recovery_task = asyncio.create_task(order_recovery_loop())
    autotrader_task = asyncio.create_task(autotrader_loop())
    try:
        yield
    finally:
        task.cancel()
        accounting_task.cancel()
        order_recovery_task.cancel()
        autotrader_task.cancel()
        await asyncio.gather(task, accounting_task, order_recovery_task, autotrader_task, return_exceptions=True)
        _runtime_status["engine_running"] = False


app = FastAPI(title="Botko Engine", docs_url=None, redoc_url=None, lifespan=lifespan)
_security = HTTPBasic()


def require_dashboard_auth(credentials: HTTPBasicCredentials = Depends(_security)) -> str:
    """Protect the dashboard and all data endpoints, including GET requests."""
    expected_user = os.getenv("BOTKO_DASHBOARD_USER", "").strip()
    expected_password = os.getenv("BOTKO_DASHBOARD_PASSWORD", "")
    if not expected_user or len(expected_password) < 16:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard authentication is not configured. Set BOTKO_DASHBOARD_USER and a password of at least 16 characters.",
        )
    user_ok = secrets.compare_digest(credentials.username, expected_user)
    password_ok = secrets.compare_digest(credentials.password, expected_password)
    if not (user_ok and password_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid dashboard credentials.",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


_client: OKXClient | None = None
_client_error: str | None = None
_store: SQLiteStore | None = None
_accounting_service: AccountingService | None = None
_store_error: str | None = None

try:
    _settings = Settings.from_env()
    if _settings.mode != "DEMO":
        raise ConfigurationError("Povolený je iba DEMO režim.")
    _client = OKXClient(_settings)
    # Initialize the persistent accounting database at startup. On Render, set
    # BOTKO_DB_PATH=/var/data/botko_engine.sqlite3 and mount a persistent disk.
    try:
        _store = SQLiteStore(_settings.database_path)
        defaults = {
            "capital_usdc": os.getenv("BOTKO_CAPITAL_USDC", "1000"),
            "max_order_usdc": os.getenv("BOTKO_MAX_ORDER_USDC", "1000"),
            "max_position_usdc": os.getenv("BOTKO_MAX_POSITION_USDC", "1000"),
            "max_exposure_usdc": os.getenv("BOTKO_MAX_EXPOSURE_USDC", "1000"),
            "max_open_positions": os.getenv("BOTKO_MAX_OPEN_POSITIONS", "4"),
        }
        if not _store.get_engine_settings():
            _store.save_engine_settings(defaults, int(time.time() * 1000))
        _accounting_service = AccountingService(_client, _store)
        try:
            _accounting_service.rebuild_monthly_archives()
        except Exception as archive_exc:
            # Archive repair must never make the authoritative SQLite ledger unavailable.
            _runtime_status["archive_recovery_error"] = type(archive_exc).__name__
    except Exception as store_exc:
        _store_error = type(store_exc).__name__
except Exception as exc:
    _client_error = str(exc)


class OrderReconcileRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    client_order_id: str = Field(min_length=1, max_length=32)
    confirmation: str = Field(min_length=8, max_length=80)


class RiskSettingsRequest(BaseModel):
    capital_usdc: str = Field(min_length=1, max_length=40)
    max_order_usdc: str = Field(min_length=1, max_length=40)
    max_position_usdc: str = Field(min_length=1, max_length=40)
    max_exposure_usdc: str = Field(min_length=1, max_length=40)
    max_open_positions: int = Field(ge=1, le=50)


class StrategyEvalRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    timeframe: str = Field(default="15m", pattern="^(3m|5m|8m|10m|15m|30m|1H|2H|4H|1h|2h|4h)$")


class OrderRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    side: str = Field(pattern="^(BUY|SELL|buy|sell)$")
    size: str = Field(min_length=1, max_length=40)
    price: str = Field(min_length=1, max_length=40)
    confirmation: str = Field(min_length=8, max_length=80)


class AutoTraderSwitchRequest(BaseModel):
    confirmation: str = Field(default="", max_length=80)


class ExitPreviewRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    timeframe: str = Field(default="15m", pattern="^(3m|5m|8m|10m|15m|30m|1H|2H|4H|1h|2h|4h)$")


async def engine_monitor_loop() -> None:
    """Operational heartbeat: refresh OKX connectivity, account, USDC and allowlist."""
    _runtime_status["engine_running"] = True
    while True:
        try:
            if _client is None:
                raise RuntimeError(_client_error or "OKX klient nie je nakonfigurovaný.")
            if not all((_client.settings.api_key, _client.settings.secret, _client.settings.passphrase)):
                _runtime_status["api_reachable"] = False
                _runtime_status["account_connected"] = False
                _runtime_status["last_error"] = "OKX DEMO API údaje nie sú nakonfigurované."
                _runtime_status["last_cycle_ms"] = int(time.time() * 1000)
                await asyncio.sleep(30)
                continue
            health = await asyncio.to_thread(_client.health_check)
            _runtime_status["api_reachable"] = bool(health.get("ok"))
            _runtime_status["latency_ms"] = health.get("latency_ms")
            _runtime_status["account_connected"] = False
            _runtime_status["account_error"] = None
            _runtime_status["pairs_count"] = None
            _runtime_status["pairs"] = []
            _runtime_status["usdc"] = None
            _runtime_status["available_usdc"] = None
            if health.get("ok") and _store is not None:
                _client.settings.require_credentials()
                pairs, balance = await asyncio.gather(
                    asyncio.to_thread(_client.get_account_allowed_usdc_spot_pairs),
                    asyncio.to_thread(_client.get_balance, "USDC"),
                )
                rows = balance.get("data") or []
                details = rows[0].get("details", []) if rows and isinstance(rows[0], dict) else []
                usdc = next((r for r in details if str(r.get("ccy", "")).upper() == "USDC"), None)
                _runtime_status["pairs_count"] = len(pairs)
                _runtime_status["pairs"] = sorted(pairs)[:100]
                _runtime_status["usdc"] = (usdc or {}).get("cashBal")
                _runtime_status["available_usdc"] = (usdc or {}).get("availBal")
                _runtime_status["account_connected"] = True
            account_message = None if _runtime_status["account_connected"] else (
                "OKX API je dostupné, ale DEMO účet alebo USDC zostatok sa nepodarilo načítať."
                if health.get("ok") else health.get("message")
            )
            _runtime_status["account_error"] = account_message
            _runtime_status["last_error"] = account_message
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["last_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["account_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["account_connected"] = False
        _runtime_status["last_cycle_ms"] = int(time.time() * 1000)
        await asyncio.sleep(30)


def unresolved_order_status(store) -> dict[str, Any] | None:
    """Read unresolved intent for the dashboard without letting a storage error escape."""
    if store is None:
        return None
    try:
        pending = store.get_unresolved_order_intent()
    except Exception as exc:
        return {
            "resolved": False,
            "status": "UNKNOWN",
            "storage_error": type(exc).__name__,
        }
    if not pending:
        return None
    return {
        "client_order_id": pending.get("client_order_id"),
        "instrument": pending.get("instrument"),
        "side": pending.get("side"),
        "status": pending.get("status"),
        "resolved": False,
    }


async def order_recovery_loop() -> None:
    """Poll persisted uncertain DEMO orders and reconcile them without submitting new orders."""
    while True:
        try:
            if (_order_service is not None and _store is not None and _client is not None
                    and all((_client.settings.api_key, _client.settings.secret, _client.settings.passphrase))):
                pending = _store.get_unresolved_order_intent()
                if pending:
                    result = await asyncio.to_thread(_order_service.reconcile_pending_order)
                    _runtime_status["unresolved_order"] = None if result and result.get("resolved") else unresolved_order_status(_store)
                else:
                    _runtime_status["unresolved_order"] = None
                _runtime_status["order_recovery_error"] = None
                _runtime_status["last_order_recovery_ms"] = int(time.time() * 1000)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["order_recovery_error"] = type(exc).__name__
            _runtime_status["unresolved_order"] = unresolved_order_status(_store)
            _runtime_status["last_order_recovery_ms"] = int(time.time() * 1000)
        await asyncio.sleep(30)


async def autotrader_loop() -> None:
    """Run the DEMO auto-trader. Idle (no OKX calls) while any switch is off."""
    while True:
        try:
            if _autotrader is not None and _client is not None and all(
                (_client.settings.api_key, _client.settings.secret, _client.settings.passphrase)
            ):
                await asyncio.to_thread(_autotrader.run_cycle)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["autotrader_error"] = f"{type(exc).__name__}: {exc}"
        await asyncio.sleep(20)


def accounting_sync_delay_seconds(*, sync_state: str, pending: int, failed: int) -> int:
    """Retry unfinished or failed reconciliation quickly; keep idle polling conservative."""
    if sync_state in {"pending", "error"} or pending > 0 or failed > 0:
        return 60
    return 900


async def accounting_reconciliation_loop() -> None:
    """Initial 90-day discovery, resumable order batches, then rolling 7-day sync."""
    first_run = True
    while True:
        started_ms = int(time.time() * 1000)
        credentials_ready = bool(
            _client is not None
            and all((_client.settings.api_key, _client.settings.secret, _client.settings.passphrase))
        )
        _runtime_status["accounting_credentials_ready"] = credentials_ready
        try:
            if _accounting_service is None or _client is None:
                _runtime_status["accounting_sync_state"] = "unavailable"
                _runtime_status["accounting_last_stage"] = "initialization"
                _runtime_status["accounting_error"] = "OKX klient alebo účtovná služba nie je inicializovaná."
            elif not credentials_ready:
                _runtime_status["accounting_sync_state"] = "waiting_credentials"
                _runtime_status["accounting_last_stage"] = "credentials"
                _runtime_status["accounting_error"] = "OKX API credentials nie sú kompletne nakonfigurované."
            else:
                _runtime_status["accounting_sync_state"] = "running"
                _runtime_status["accounting_last_attempt_ms"] = started_ms
                _runtime_status["accounting_last_stage"] = "fills_history"
                _runtime_status["accounting_pages_fetched"] = 0
                _runtime_status["accounting_progress_updated_ms"] = started_ms
                days = 90 if first_run else 7

                def report_accounting_progress(progress: dict) -> None:
                    _runtime_status["accounting_last_stage"] = str(progress.get("stage") or "fills_history")
                    _runtime_status["accounting_pages_fetched"] = int(progress.get("pages_fetched", 0))
                    _runtime_status["accounting_fills_seen"] = int(progress.get("fills_seen", 0))
                    _runtime_status["accounting_orders_processed_this_run"] = int(progress.get("orders_processed", 0))
                    _runtime_status["accounting_orders_pending"] = int(progress.get("orders_pending", 0))
                    _runtime_status["accounting_orders_failed"] = int(progress.get("orders_failed", 0))
                    _runtime_status["accounting_progress_updated_ms"] = int(time.time() * 1000)

                fills = await asyncio.to_thread(
                    _accounting_service.sync_recent_fills, days,
                    max_total_pages=500, max_duration_seconds=300,
                    max_orders_per_run=100, progress_callback=report_accounting_progress,
                )
                # The full discovery pass has been durably queued in SQLite. Future
                # cycles can process the remaining orders in 7-day rolling windows.
                first_run = False
                _runtime_status["accounting_pages_fetched"] = int(fills.get("pages_fetched", 0))
                _runtime_status["accounting_fills_seen"] = int(fills.get("fills_seen", 0))
                _runtime_status["accounting_orders_seen"] = int(fills.get("orders_seen", 0))
                _runtime_status["accounting_orders_reconciled"] = int(fills.get("orders_reconciled", 0))
                _runtime_status["accounting_orders_pending"] = int(fills.get("orders_pending", 0))
                _runtime_status["accounting_orders_failed"] = int(fills.get("orders_failed", 0))
                _runtime_status["accounting_orders_processed_this_run"] = int(fills.get("orders_processed_this_run", 0))
                _runtime_status["accounting_queue_failures"] = fills.get("queue_failures", [])
                _runtime_status["fills_inserted"] = int(fills.get("fills_inserted", 0))
                if not fills.get("complete", False):
                    _runtime_status["accounting_sync_state"] = "pending" if fills.get("orders_pending", 0) else "error"
                    _runtime_status["accounting_last_stage"] = "order_reconciliation"
                    first_failure = (fills.get("queue_failures") or fills.get("failures") or [{}])[0]
                    failure_text = first_failure.get("error") if isinstance(first_failure, dict) else None
                    _runtime_status["accounting_error"] = (
                        f"Účtovná fronta ešte nie je dokončená: {fills.get('orders_reconciled', 0)} "
                        f"hotových, {fills.get('orders_pending', 0)} čaká, "
                        f"{fills.get('orders_failed', 0)} s chybou."
                        + (f" Príklad chyby: {failure_text}" if failure_text else "")
                    )
                    _runtime_status["last_accounting_sync_ms"] = int(time.time() * 1000)
                else:
                    _runtime_status["accounting_last_stage"] = "account_movements"
                    # Clear the previous cycle's counters so a failed movement fetch
                    # cannot leave stale diagnostics looking like a fresh success.
                    for key in (
                        "accounting_movements_seen", "movements_inserted",
                        "accounting_movements_raw_deposits", "accounting_movements_raw_withdrawals",
                        "accounting_movements_deposit_pages", "accounting_movements_withdrawal_pages",
                        "accounting_movements_deposits_eligible", "accounting_movements_withdrawals_eligible",
                        "accounting_movements_deposits_in_window", "accounting_movements_withdrawals_in_window",
                    ):
                        _runtime_status[key] = 0
                    _runtime_status["accounting_movements_deposit_states"] = {}
                    _runtime_status["accounting_movements_withdrawal_states"] = {}
                    _runtime_status["accounting_movements_window_start_ms"] = None
                    _runtime_status["accounting_movements_window_days"] = days
                    _runtime_status["accounting_movements_diagnostics_updated_ms"] = int(time.time() * 1000)
                    movements = await asyncio.to_thread(_accounting_service.sync_account_movements, days)
                    _runtime_status["accounting_movements_seen"] = int(movements.get("seen", 0))
                    _runtime_status["movements_inserted"] = int(movements.get("inserted", 0))
                    _runtime_status["accounting_movements_raw_deposits"] = int(movements.get("deposits_raw_seen", 0))
                    _runtime_status["accounting_movements_raw_withdrawals"] = int(movements.get("withdrawals_raw_seen", 0))
                    _runtime_status["accounting_movements_deposit_pages"] = int(movements.get("deposits_pages", 0))
                    _runtime_status["accounting_movements_withdrawal_pages"] = int(movements.get("withdrawals_pages", 0))
                    _runtime_status["accounting_movements_deposit_states"] = movements.get("deposits_state_counts", {})
                    _runtime_status["accounting_movements_withdrawal_states"] = movements.get("withdrawals_state_counts", {})
                    _runtime_status["accounting_movements_deposits_eligible"] = int(movements.get("deposits_eligible", 0))
                    _runtime_status["accounting_movements_withdrawals_eligible"] = int(movements.get("withdrawals_eligible", 0))
                    _runtime_status["accounting_movements_deposits_in_window"] = int(movements.get("deposits_in_window", 0))
                    _runtime_status["accounting_movements_withdrawals_in_window"] = int(movements.get("withdrawals_in_window", 0))
                    _runtime_status["accounting_movements_window_start_ms"] = movements.get("window_start_ms")
                    _runtime_status["accounting_movements_diagnostics_updated_ms"] = int(time.time() * 1000)
                    completed_ms = int(time.time() * 1000)
                    _runtime_status["accounting_sync_state"] = "ok"
                    _runtime_status["accounting_last_stage"] = "complete"
                    _runtime_status["accounting_error"] = None
                    _runtime_status["accounting_queue_failures"] = []
                    _runtime_status["last_accounting_sync_ms"] = completed_ms
                    _runtime_status["accounting_last_success_ms"] = completed_ms
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["accounting_sync_state"] = "error"
            _runtime_status["accounting_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["last_accounting_sync_ms"] = int(time.time() * 1000)
        finally:
            _runtime_status["accounting_last_duration_ms"] = max(0, int(time.time() * 1000) - started_ms)
        delay_seconds = accounting_sync_delay_seconds(
            sync_state=str(_runtime_status.get("accounting_sync_state") or "error"),
            pending=int(_runtime_status.get("accounting_orders_pending") or 0),
            failed=int(_runtime_status.get("accounting_orders_failed") or 0),
        )
        await asyncio.sleep(delay_seconds)


def current_risk_settings() -> dict[str, str]:
    defaults = {
        "capital_usdc": os.getenv("BOTKO_CAPITAL_USDC", "1000"),
        "max_order_usdc": os.getenv("BOTKO_MAX_ORDER_USDC", "1000"),
        "max_position_usdc": os.getenv("BOTKO_MAX_POSITION_USDC", "1000"),
        "max_exposure_usdc": os.getenv("BOTKO_MAX_EXPOSURE_USDC", "1000"),
        "max_open_positions": os.getenv("BOTKO_MAX_OPEN_POSITIONS", "4"),
    }
    if _store is None:
        return defaults
    saved = _store.get_engine_settings()
    return {**defaults, **saved}


def snapshot() -> dict[str, Any]:
    """Return the latest background engine snapshot without triggering API calls."""
    has_credentials = bool(_client and all((_client.settings.api_key, _client.settings.secret, _client.settings.passphrase)))
    if _client is None:
        message = _client_error or "OKX klient nie je nakonfigurovaný."
    elif not has_credentials:
        message = "OKX DEMO API údaje zatiaľ nie sú nakonfigurované."
    elif _runtime_status.get("account_connected"):
        message = "OKX DEMO účet pripojený; motor pravidelne obnovuje stav."
    elif _runtime_status.get("api_reachable"):
        message = "OKX API je dostupné, ale DEMO účet sa nepodarilo načítať."
    else:
        message = _runtime_status.get("last_error") or "Čakám na prvú kontrolu OKX."
    auto_active = False
    if _autotrader is not None:
        try:
            auto_active = _autotrader.env_allows() and _autotrader.switch_on()
        except Exception:
            auto_active = False
    return {
        "engine": "BOTKO ENGINE", "mode": "DEMO", "region": "EEA",
        "trading_enabled": auto_active,
        "strategy": "APEX 6.12 RSI 3 ZONES" + (" – AUTO DEMO" if auto_active else " – SIGNÁLY ONLY"),
        "strategy_connected": _strategy is not None,
        "strategy_execution": "ENABLED_DEMO" if auto_active else "DISABLED",
        "engine_running": bool(_runtime_status.get("engine_running")),
        "account_connected": bool(_runtime_status.get("account_connected")),
        "api_reachable": bool(_runtime_status.get("api_reachable")),
        "latency_ms": _runtime_status.get("latency_ms"),
        "usdc": _runtime_status.get("usdc"),
        "available_usdc": _runtime_status.get("available_usdc"),
        "pairs_count": _runtime_status.get("pairs_count"),
        "pairs": list(_runtime_status.get("pairs") or []),
        "message": message,
        "accounting_storage_ready": _store is not None,
        "last_cycle_ms": _runtime_status.get("last_cycle_ms"),
        "last_error": _runtime_status.get("last_error"),
        "order_execution_enabled": os.getenv("BOTKO_ORDER_EXECUTION_ENABLED", "0").strip() == "1",
        "last_accounting_sync_ms": _runtime_status.get("last_accounting_sync_ms"),
        "accounting_error": _runtime_status.get("accounting_error"),
        "accounting_sync_state": _runtime_status.get("accounting_sync_state"),
        "accounting_credentials_ready": bool(_runtime_status.get("accounting_credentials_ready")),
        "accounting_last_attempt_ms": _runtime_status.get("accounting_last_attempt_ms"),
        "accounting_last_success_ms": _runtime_status.get("accounting_last_success_ms"),
        "accounting_last_duration_ms": _runtime_status.get("accounting_last_duration_ms"),
        "accounting_last_stage": _runtime_status.get("accounting_last_stage"),
        "accounting_pages_fetched": _runtime_status.get("accounting_pages_fetched", 0),
        "accounting_orders_pending": _runtime_status.get("accounting_orders_pending", 0),
        "accounting_orders_failed": _runtime_status.get("accounting_orders_failed", 0),
        "accounting_orders_processed_this_run": _runtime_status.get("accounting_orders_processed_this_run", 0),
        "accounting_queue_failures": _runtime_status.get("accounting_queue_failures", []),
        "account_error": _runtime_status.get("account_error"),
        "accounting_progress_updated_ms": _runtime_status.get("accounting_progress_updated_ms"),
        "accounting_fills_seen": _runtime_status.get("accounting_fills_seen", 0),
        "accounting_orders_seen": _runtime_status.get("accounting_orders_seen", 0),
        "accounting_orders_reconciled": _runtime_status.get("accounting_orders_reconciled", 0),
        "accounting_movements_seen": _runtime_status.get("accounting_movements_seen", 0),
        "accounting_movements_raw_deposits": _runtime_status.get("accounting_movements_raw_deposits", 0),
        "accounting_movements_raw_withdrawals": _runtime_status.get("accounting_movements_raw_withdrawals", 0),
        "accounting_movements_deposit_pages": _runtime_status.get("accounting_movements_deposit_pages", 0),
        "accounting_movements_withdrawal_pages": _runtime_status.get("accounting_movements_withdrawal_pages", 0),
        "accounting_movements_deposit_states": _runtime_status.get("accounting_movements_deposit_states", {}),
        "accounting_movements_withdrawal_states": _runtime_status.get("accounting_movements_withdrawal_states", {}),
        "accounting_movements_deposits_eligible": _runtime_status.get("accounting_movements_deposits_eligible", 0),
        "accounting_movements_withdrawals_eligible": _runtime_status.get("accounting_movements_withdrawals_eligible", 0),
        "accounting_movements_deposits_in_window": _runtime_status.get("accounting_movements_deposits_in_window", 0),
        "accounting_movements_withdrawals_in_window": _runtime_status.get("accounting_movements_withdrawals_in_window", 0),
        "accounting_movements_window_start_ms": _runtime_status.get("accounting_movements_window_start_ms"),
        "accounting_movements_window_days": _runtime_status.get("accounting_movements_window_days"),
        "accounting_movements_diagnostics_updated_ms": _runtime_status.get("accounting_movements_diagnostics_updated_ms"),
        "last_order_recovery_ms": _runtime_status.get("last_order_recovery_ms"),
        "order_recovery_error": _runtime_status.get("order_recovery_error"),
        "unresolved_order": _runtime_status.get("unresolved_order"),
        "fills_inserted": _runtime_status.get("fills_inserted", 0),
        "movements_inserted": _runtime_status.get("movements_inserted", 0),
        "risk_settings": current_risk_settings(),
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(_: str = Depends(require_dashboard_auth)) -> str:
    return PAGE


@app.post("/api/strategy/evaluate")
async def evaluate_apex_strategy(payload: StrategyEvalRequest, _: str = Depends(require_dashboard_auth)):
    """Read-only strategy preview. This endpoint never submits an order."""
    if _strategy is None or _client is None:
        raise HTTPException(status_code=503, detail="APEX stratégia alebo OKX klient nie je pripravený.")
    try:
        instrument = _client.require_account_allowed_usdc_spot_pair(payload.instrument)
        result = await asyncio.to_thread(_strategy.evaluate, instrument, payload.timeframe.lower())
        return JSONResponse({**result, "mode": "DEMO", "order_submitted": False,
                             "execution_enabled": False}, headers={"Cache-Control": "no-store"})
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Vyhodnotenie stratégie zlyhalo ({type(exc).__name__}).") from exc


@app.get("/api/autotrader")
def autotrader_status(_: str = Depends(require_dashboard_auth)):
    if _autotrader is None:
        return JSONResponse({"available": False, "active": False, "mode": "DEMO",
                             "error": _runtime_status.get("autotrader_error")
                             or "Auto-trader nie je inicializovaný (chýba OKX klient, úložisko alebo stratégia)."},
                            headers={"Cache-Control": "no-store"})
    try:
        payload = {"available": True, **_autotrader.status(), "error": _runtime_status.get("autotrader_error")}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Stav auto-tradera nie je dostupný ({type(exc).__name__}).") from exc
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.post("/api/autotrader/enable")
def autotrader_enable(payload: AutoTraderSwitchRequest, _: str = Depends(require_dashboard_auth)):
    if payload.confirmation != AUTOTRADER_CONFIRMATION:
        raise HTTPException(status_code=400, detail=f"Na zapnutie napíš presne {AUTOTRADER_CONFIRMATION}.")
    if _autotrader is None:
        raise HTTPException(status_code=503, detail="Auto-trader nie je inicializovaný.")
    try:
        _autotrader.enable()
    except PermissionError as exc:
        raise HTTPException(status_code=423, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"status": "enabled", **_autotrader.status()}, headers={"Cache-Control": "no-store"})


@app.post("/api/autotrader/disable")
def autotrader_disable(payload: AutoTraderSwitchRequest, _: str = Depends(require_dashboard_auth)):
    """Kill switch: always allowed. Orders already in flight are still reconciled."""
    if _autotrader is None:
        if _store is not None:
            _store.save_engine_settings({"auto_trading_enabled": "0"}, int(time.time() * 1000))
        return JSONResponse({"status": "disabled", "available": False}, headers={"Cache-Control": "no-store"})
    _autotrader.disable("Vypnuté z dashboardu.")
    return JSONResponse({"status": "disabled", **_autotrader.status()}, headers={"Cache-Control": "no-store"})


@app.get("/api/settings/risk")
def get_risk_settings(_: str = Depends(require_dashboard_auth)):
    return JSONResponse(current_risk_settings(), headers={"Cache-Control": "no-store"})


@app.get("/api/runtime-storage-diagnostics")
def runtime_storage_diagnostics(_: str = Depends(require_dashboard_auth)):
    if _store is None:
        raise HTTPException(status_code=503, detail="Persistentné úložisko nie je pripravené.")
    try:
        result = _store.runtime_storage_diagnostics()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Diagnostika SQLite nie je dostupná ({type(exc).__name__}).",
        ) from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})


@app.put("/api/settings/risk")
def update_risk_settings(payload: RiskSettingsRequest, _: str = Depends(require_dashboard_auth)):
    if _store is None:
        raise HTTPException(status_code=503, detail="Persistentné úložisko nie je pripravené.")
    try:
        values = {
            "capital_usdc": Decimal(payload.capital_usdc),
            "max_order_usdc": Decimal(payload.max_order_usdc),
            "max_position_usdc": Decimal(payload.max_position_usdc),
            "max_exposure_usdc": Decimal(payload.max_exposure_usdc),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Limity musia byť platné desatinné čísla.") from exc
    if any((not value.is_finite() or value <= 0) for value in values.values()):
        raise HTTPException(status_code=400, detail="Všetky USDC limity musia byť kladné konečné čísla.")
    capital = values["capital_usdc"]
    if values["max_order_usdc"] > values["max_position_usdc"]:
        raise HTTPException(status_code=400, detail="Limit objednávky nesmie byť vyšší ako limit jednej pozície.")
    if values["max_position_usdc"] > values["max_exposure_usdc"]:
        raise HTTPException(status_code=400, detail="Limit jednej pozície nesmie byť vyšší ako celková expozícia.")
    if values["max_exposure_usdc"] > capital:
        raise HTTPException(status_code=400, detail="Celková expozícia nesmie prekročiť pridelený kapitál.")
    settings = {key: format(value, "f") for key, value in values.items()}
    settings["max_open_positions"] = str(payload.max_open_positions)
    _store.save_engine_settings(settings, int(time.time() * 1000))
    return JSONResponse({"status": "saved", "risk_settings": settings},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def api_status(_: str = Depends(require_dashboard_auth)):
    return JSONResponse(
        snapshot(),
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


@app.get("/api/positions")
def list_demo_positions(_: str = Depends(require_dashboard_auth)):
    if _position_manager is None:
        raise HTTPException(status_code=503, detail="Position Manager nie je inicializovaný.")
    try:
        positions = [position.as_dict() for position in _position_manager.list_open_positions()]
        return JSONResponse({"mode": "DEMO", "positions": positions, "count": len(positions)},
                            headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Načítanie pozícií z účtovných fillov zlyhalo ({type(exc).__name__}).") from exc


@app.post("/api/positions/exit-preview")
async def preview_position_exit(payload: ExitPreviewRequest, _: str = Depends(require_dashboard_auth)):
    if _position_manager is None or _exit_manager is None or _client is None:
        raise HTTPException(status_code=503, detail="Position/Exit Manager alebo OKX klient nie je inicializovaný.")
    try:
        instrument = _client.require_account_allowed_usdc_spot_pair(payload.instrument)
        position = await asyncio.to_thread(_position_manager.get_open_position, instrument)
        if position is None:
            raise HTTPException(status_code=404, detail="Pre tento instrument nemá Botko otvorenú pozíciu.")
        candles = await asyncio.to_thread(_client.get_candles, instrument, payload.timeframe.lower(), 100)
        rows = candles.get("data") or []
        confirmed = next((row for row in reversed(rows) if len(row) > 8 and str(row[8]) == "1"), None)
        if confirmed is None:
            raise HTTPException(status_code=409, detail="OKX nevrátilo potvrdenú sviečku; exit sa nevyhodnotil.")
        candle = {"timestamp_ms": int(confirmed[0]), "high": confirmed[2], "low": confirmed[3],
                  "close": confirmed[4], "confirm": confirmed[8]}
        decision = await asyncio.to_thread(_exit_manager.evaluate, position, candle)
        return JSONResponse({"position": position.as_dict(), "exit": decision.as_dict()},
                            headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except (ValueError, ConfigurationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Exit vyhodnotenie zlyhalo ({type(exc).__name__}).") from exc


@app.post("/api/orders")
def submit_demo_order(payload: OrderRequest, _: str = Depends(require_dashboard_auth)):
    if os.getenv("BOTKO_ORDER_EXECUTION_ENABLED", "0").strip() != "1":
        raise HTTPException(status_code=423, detail="Zadávanie objednávok je vypnuté. Najprv dokončíme DEMO overenie a vedome ho povolíme.")
    if payload.confirmation != "BOTKO_DEMO_ORDER_CONFIRM":
        raise HTTPException(status_code=400, detail="Chýba presný potvrdzovací reťazec DEMO objednávky.")
    if _order_service is None:
        raise HTTPException(status_code=503, detail="Order service nie je inicializovaný.")
    try:
        result = _order_service.submit_limit_ioc(
            instrument=payload.instrument, side=payload.side, size=payload.size, price=payload.price,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except (ValueError, ConfigurationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OrderOutcomeUnknown as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        # Do not expose request headers, signatures, or secrets.
        raise HTTPException(status_code=502, detail=f"OKX DEMO objednávku sa nepodarilo bezpečne potvrdiť ({type(exc).__name__}).") from exc


@app.post("/api/orders/reconcile")
def reconcile_demo_order(payload: OrderReconcileRequest, _: str = Depends(require_dashboard_auth)):
    if _order_service is None:
        raise HTTPException(status_code=503, detail="Order service nie je inicializovaný.")
    if payload.confirmation != "BOTKO_DEMO_ORDER_CONFIRM":
        raise HTTPException(status_code=400, detail="Chýba presný potvrdzovací reťazec DEMO objednávky.")
    try:
        result = _order_service.reconcile_by_client_id(
            instrument=payload.instrument, client_order_id=payload.client_order_id,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX DEMO synchronizácia sa nepodarila ({type(exc).__name__}).") from exc


@app.get("/api/accounting-diagnostics")
def accounting_diagnostics(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    return JSONResponse(
        _accounting_service.accounting_diagnostics_summary(),
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


@app.get("/api/export-accounting-discovery-csv")
def export_accounting_discovery_csv(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    content = _accounting_service.export_accounting_discovery_csv()
    return PlainTextResponse(
        content, media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="botko_okx_raw_discovery_fills.csv"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/accounting-bills-diagnostics")
def accounting_bills_diagnostics(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        result = _accounting_service.account_bills_diagnostics()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX bills history failed: {exc}") from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/accounting-recent-bills-diagnostics")
def accounting_recent_bills_diagnostics(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        result = _accounting_service.recent_account_bills_diagnostics()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX recent bills history failed: {exc}") from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/accounting-historical-bills-reconciliation")
def accounting_historical_bills_reconciliation(
    days_back: int = 90, start_ms: int | None = None, end_ms: int | None = None,
    include_unmatched_details: bool = False, max_total_pages: int = 200,
    _: str = Depends(require_dashboard_auth),
):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        result = _accounting_service.historical_account_bills_reconciliation(
            days_back=days_back, start_ms=start_ms, end_ms=end_ms,
            include_unmatched_details=include_unmatched_details,
            max_total_pages=max_total_pages,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX historical bills reconciliation failed: {exc}") from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/export-okx-account-bills-csv")
def export_okx_account_bills_csv(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        content = _accounting_service.export_account_bills_archive_csv()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX bills history failed: {exc}") from exc
    return PlainTextResponse(
        content, media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="botko_okx_account_bills_archive.csv"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/export-tax-csv")
def export_tax_csv(month: str | None = None, _: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        content = _accounting_service.export_tax_csv(month)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    filename = f"botko_okx_{month}.csv" if month else "botko_okx_all_fills.csv"
    return PlainTextResponse(content, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@app.get("/api/tax-archives")
def list_tax_archives(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    return {"status": "success", "archives": _accounting_service.list_tax_archives()}


@app.get("/api/tax-archives/{month}")
def download_tax_archive(month: str, _: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        content = _accounting_service.read_tax_archive(month)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    filename = f"botko_okx_{month}.csv"
    return PlainTextResponse(content, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@app.get("/api/export-movements-csv")
def export_movements_csv(month: str | None = None, _: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        content = _accounting_service.export_movements_csv(month)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    filename = f"botko_movements_{month}.csv" if month else "botko_movements_all.csv"
    return PlainTextResponse(content, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@app.get("/api/movement-archives")
def list_movement_archives(_: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    return {"status": "success", "archives": _accounting_service.list_movement_archives()}


@app.get("/api/movement-archives/{month}")
def download_movement_archive(month: str, _: str = Depends(require_dashboard_auth)):
    if _accounting_service is None:
        raise HTTPException(status_code=503, detail="Účtovná databáza nie je pripravená.")
    try:
        content = _accounting_service.read_movement_archive(month)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    filename = f"botko_movements_{month}.csv"
    return PlainTextResponse(content, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@app.get("/health")
def health():
    return {"ok": True, "service": "botko-engine", "mode": "DEMO"}


PAGE = r"""<!doctype html>
<html lang="sk">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>BOTKO ENGINE</title>
<style>
:root{color-scheme:dark;--bg:#090d16;--panel:#111827;--panel2:#151f31;--line:#253249;--muted:#91a0b8;--text:#edf3ff;--cyan:#54d6e8;--green:#4bd6a0;--amber:#f3bd62}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 70% -15%,#1b3450 0,transparent 42%),var(--bg);color:var(--text);font:15px/1.5 Inter,Segoe UI,Arial,sans-serif}
.wrap{max-width:1180px;margin:auto;padding:28px 22px 50px}.top{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:26px}
.brand{display:flex;align-items:center;gap:13px}.logo{width:45px;height:45px;border:1px solid #2e6071;border-radius:13px;display:grid;place-items:center;color:var(--cyan);font-weight:900;font-size:20px;background:#102633}
h1{font-size:20px;letter-spacing:.13em;margin:0}.sub{color:var(--muted);font-size:12px;letter-spacing:.12em}
.pill{border:1px solid #286a5b;color:#75e4bd;background:#102a27;padding:7px 12px;border-radius:30px;font-size:12px;font-weight:700;letter-spacing:.08em}
.hero{padding:25px;border:1px solid var(--line);border-radius:18px;background:linear-gradient(120deg,#142438,#101827 65%);display:flex;justify-content:space-between;align-items:center;gap:20px;flex-wrap:wrap;margin-bottom:18px}
.eyebrow{color:var(--cyan);font-size:11px;font-weight:800;letter-spacing:.18em}.hero h2{font-size:clamp(23px,4vw,34px);margin:7px 0 4px}.hero p{margin:0;color:var(--muted)}
.hero-status{min-width:170px;text-align:right}.status-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--amber);margin-right:8px;box-shadow:0 0 12px currentColor}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:14px 0}.card{background:linear-gradient(160deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:15px;padding:18px;min-height:130px}
.k{font-size:11px;letter-spacing:.12em;color:var(--muted);font-weight:700}.v{font-size:25px;font-weight:750;margin:12px 0 4px;overflow-wrap:anywhere}.hint{font-size:12px;color:var(--muted)}
.section{margin-top:20px;background:var(--panel);border:1px solid var(--line);border-radius:15px;padding:20px}.section-head{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:14px}.section h3{margin:0;font-size:14px;letter-spacing:.1em}
.tag{font-size:11px;color:var(--amber);border:1px solid #68512e;border-radius:20px;padding:4px 9px}
.pairs{display:flex;flex-wrap:wrap;gap:8px}.pair{padding:7px 10px;background:#0d1725;border:1px solid #26364d;border-radius:8px;font-size:12px;color:#c5d5e9}
.notice{color:var(--muted);font-size:13px;margin:0}.notice strong{color:var(--amber)}.bottom{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--muted);font-size:11px;margin-top:18px}
button{border:1px solid #2e6575;background:#12313d;color:#b9f4fa;border-radius:9px;padding:9px 13px;font-weight:700;cursor:pointer}button:hover{background:#194455}
 .diag-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.diag-card{background:#0d1725;border:1px solid #26364d;border-radius:10px;padding:13px}.diag-card .k{font-size:11px;color:var(--muted);font-weight:700}.diag-card .v{font-size:20px;font-weight:800;margin:8px 0}.diag-card .hint{font-size:11px;color:var(--muted)}@media(max-width:850px){.diag-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:480px){.diag-grid{grid-template-columns:1fr}.settings-grid{grid-template-columns:1fr}}.settings-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:13px}.field{display:flex;flex-direction:column;gap:6px}.field label{font-size:12px;color:var(--muted);font-weight:700}.field input{width:100%;background:#0b1421;border:1px solid #2b3a50;border-radius:9px;color:var(--text);padding:11px;font:inherit}.field input:focus{outline:2px solid #286a7a}.actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:16px}.actions .notice{min-height:20px}@media(max-width:480px){.settings-grid{grid-template-columns:1fr}}
@media(max-width:850px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:480px){.wrap{padding:18px 13px}.grid{grid-template-columns:1fr 1fr;gap:9px}.card{padding:13px;min-height:112px}.v{font-size:20px}.hero{padding:18px}.hero-status{text-align:left}}
</style></head>
<body><main class="wrap">
<header class="top"><div class="brand"><div class="logo">B</div><div><h1>BOTKO ENGINE</h1><div class="sub">MODULAR SPOT TRADING SYSTEM</div></div></div><div class="pill">● DEMO ONLY</div></header>
<section class="hero"><div><div class="eyebrow">ENGINE CONTROL CENTER</div><h2>Botko Engine <span style="color:var(--cyan)">v1.1</span></h2><p>Samostatný engine · OKX EEA · SPOT / USDC</p></div><div class="hero-status"><div id="connection"><span class="status-dot"></span>ČAKÁM NA KONTROLU</div><div class="hint" id="latency">OKX API</div></div></section>
<section class="grid">
<div class="card"><div class="k">REŽIM ÚČTU</div><div class="v" style="color:var(--green)">DEMO</div><div class="hint">LIVE je zablokovaný</div></div>
<div class="card"><div class="k">USDC ZOSTATOK</div><div class="v" id="balance">—</div><div class="hint" id="available">Dostupné: —</div></div>
<div class="card"><div class="k">OKX EEA SPOJENIE</div><div class="v" id="api">—</div><div class="hint">Read-only kontrola</div></div>
<div class="card"><div class="k">POVOLENÉ PÁRY</div><div class="v" id="paircount">—</div><div class="hint">SPOT / USDC pre účet</div></div>
</section>
<section class="section"><div class="section-head"><h3>OBCHODNÝ UNIVERZUM</h3><span class="tag">IBA SPOT · USDC</span></div><div class="pairs" id="pairs"><span class="hint">Páry sa načítajú po pripojení účtu.</span></div></section>
<section class="grid">
<div class="card"><div class="k">STRATÉGIA</div><div class="v">APEX 6.12</div><div class="hint">RSI 3 zóny · potvrdené sviečky</div></div>
<div class="card"><div class="k">OBJEDNÁVKY</div><div class="v">DEMO IOC</div><div class="hint">Limit IOC · jedna objednávka naraz</div></div>
<div class="card"><div class="k">ÚČTOVNÍCTVO</div><div class="v">SQLite</div><div class="hint">Fill-y, poplatky, pohyby, mesačné CSV</div></div>
<div class="card"><div class="k">AUTOMATICKÉ OBCHODOVANIE</div><div class="v" id="auto-state" style="color:var(--amber)">OFF</div><div class="hint" id="auto-state-hint">DEMO auto-trader je vypnutý</div></div>
</section>
<section class="section" id="autotrader">
 <div class="section-head"><h3>AUTOMATICKÉ DEMO OBCHODOVANIE</h3><button onclick="loadAutoTrader()">OBNOVIŤ ↻</button></div>
 <p class="notice" style="margin-bottom:14px">Iba OKX DEMO. Beží len ak sú na Renderi nastavené <strong>BOTKO_ORDER_EXECUTION_ENABLED=1</strong> a <strong>BOTKO_AUTO_TRADING_ENABLED=1</strong> a zároveň je tu zapnutý vypínač. Tlačidlo VYPNÚŤ funguje vždy (kill switch).</p>
 <div class="diag-grid">
  <div class="diag-card"><div class="k">PROSTREDIE</div><div class="v" id="auto-env">—</div><div class="hint" id="auto-config">—</div></div>
  <div class="diag-card"><div class="k">VYPÍNAČ</div><div class="v" id="auto-switch">—</div><div class="hint" id="auto-mode">Režim vstupov: —</div></div>
  <div class="diag-card"><div class="k">ČAKAJÚCA OBJEDNÁVKA</div><div class="v" id="auto-pending">—</div><div class="hint" id="auto-exits">Exity: —</div></div>
  <div class="diag-card"><div class="k">POSLEDNÝ CYKLUS</div><div class="v" id="auto-cycle">—</div><div class="hint" id="auto-cycle-time">—</div></div>
 </div>
 <p class="notice" id="auto-halt" style="margin-top:12px"></p>
 <div class="actions"><button onclick="enableAutoTrader()">ZAPNÚŤ AUTO DEMO</button><button onclick="disableAutoTrader()" style="border-color:#7a3b3b;background:#3a1717;color:#ffc9c9">VYPNÚŤ (KILL SWITCH)</button><span class="notice" id="auto-message" aria-live="polite"></span></div>
</section>
<section class="section">
 <div class="section-head"><h3>NASTAVENIE KAPITÁLU A LIMITOV</h3><span class="tag">ULOŽENÉ V SQLITE</span></div>
 <p class="notice" style="margin-bottom:14px">Tieto hodnoty určujú budúce obchodné limity. Ich uloženie samo osebe nepovoľuje odosielanie objednávok.</p>
 <div class="settings-grid">
  <div class="field"><label for="capital_usdc">KAPITÁL PRIDELENÝ BOTKOVI (USDC)</label><input id="capital_usdc" type="number" min="0.01" step="0.01"></div>
  <div class="field"><label for="max_order_usdc">MAXIMÁLNA OBJEDNÁVKA (USDC)</label><input id="max_order_usdc" type="number" min="0.01" step="0.01"></div>
  <div class="field"><label for="max_position_usdc">MAXIMÁLNA JEDNA POZÍCIA (USDC)</label><input id="max_position_usdc" type="number" min="0.01" step="0.01"></div>
  <div class="field"><label for="max_exposure_usdc">MAXIMÁLNA CELKOVÁ EXPOZÍCIA (USDC)</label><input id="max_exposure_usdc" type="number" min="0.01" step="0.01"></div>
  <div class="field"><label for="max_open_positions">MAXIMÁLNY POČET OTVORENÝCH POZÍCIÍ</label><input id="max_open_positions" type="number" min="1" max="50" step="1"></div>
 </div>
 <div class="actions"><button onclick="saveRiskSettings()">ULOŽIŤ LIMITY</button><span class="notice" id="settings-message" aria-live="polite"></span></div>
 </section>
 <section class="section" id="runtime-storage">
  <div class="section-head"><h3>STAV DATABÁZY A REZERVÁCIÍ</h3><button onclick="loadRuntimeStorageDiagnostics()">OBNOVIŤ DIAGNOSTIKU ↻</button></div>
  <div class="diag-grid">
   <div class="diag-card"><div class="k">INTEGRITA SQLITE</div><div class="v" id="storage-integrity">—</div><div class="hint" id="storage-journal">Journal: —</div></div>
   <div class="diag-card"><div class="k">VEĽKOSŤ DATABÁZY</div><div class="v" id="storage-size">—</div><div class="hint" id="storage-wal">WAL: —</div></div>
   <div class="diag-card"><div class="k">AKTÍVNE REZERVÁCIE</div><div class="v" id="reservation-count">—</div><div class="hint" id="reservation-total">Rezervované: — USDC</div></div>
   <div class="diag-card"><div class="k">NEVYRIEŠENÉ OBJEDNÁVKY</div><div class="v" id="intent-count">—</div><div class="hint" id="intent-breakdown">PENDING: — · UNKNOWN: —</div></div>
  </div>
  <p class="notice" id="storage-message" aria-live="polite" style="margin-top:12px">Diagnostika sa načíta po prihlásení. Tento panel nič nemení v databáze.</p>
 </section>
<section class="section" id="tax-archives">
 <div class="section-head"><h3>MESAČNÉ DAŇOVÉ ARCHÍVY</h3><button onclick="loadTaxArchives()">OBNOVIŤ ARCHÍVY ↻</button></div>
 <p class="notice" style="margin-bottom:14px">Mesačné CSV výpisy sa ukladajú na trvalý disk. Ak archív chýba, Botko ho obnoví z účtovnej SQLite databázy.</p>
 <div class="settings-grid">
  <div class="field"><label for="archive-month">VYBER MESIAC</label><select id="archive-month" style="width:100%;background:#0b1421;border:1px solid #2b3a50;border-radius:9px;color:var(--text);padding:11px;font:inherit"><option value="">Načítavam mesiace…</option></select></div>
  <div class="field"><label>STIAHNUTIE VÝPISOV</label><div class="actions" style="margin-top:0"><button onclick="downloadTaxArchive()">STIAHNUŤ OBCHODY CSV</button><button onclick="downloadMovementArchive()">STIAHNUŤ POHYBY CSV</button></div></div>
 </div>
 <p class="notice" id="archive-message" aria-live="polite" style="margin-top:12px">Archívy sa načítajú po prihlásení.</p>
</section>
<section class="section"><div class="section-head"><h3>STAV SYSTÉMU</h3><button onclick="refreshStatus()">OBNOVIŤ ÚDAJE ↻</button></div><p class="notice" id="message">Dashboard je spustený lokálne. Po nastavení DEMO API údajov načíta stav účtu.</p><p class="notice" style="margin-top:12px"><strong>Bezpečnostný režim:</strong> iba OKX DEMO; LIVE je v kóde zablokovaný. Automatické obchodovanie je predvolene vypnuté. API kľúče sa nezobrazujú. Dashboard a API sú chránené prihlasovaním. Na Renderi používaj iba HTTPS.</p></section>
<div class="bottom"><span>BOTKO ENGINE · DEMO ENGINE v1.1</span><span id="updated">Zatiaľ nenačítané</span></div>
</main>
<script>
function formatStorageBytes(value){
 const bytes=Number(value||0);
 if(!Number.isFinite(bytes)||bytes<0) return '—';
 if(bytes<1024) return bytes+' B';
 if(bytes<1024*1024) return (bytes/1024).toFixed(1)+' KB';
 return (bytes/(1024*1024)).toFixed(2)+' MB';
}
async function loadRuntimeStorageDiagnostics(){
 const msg=document.getElementById('storage-message');
 try{
  const r=await fetch('/api/runtime-storage-diagnostics',{cache:'no-store'});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const d=await r.json();
  document.getElementById('storage-integrity').textContent=String(d.database?.integrity_check??'neznáme').toUpperCase();
  document.getElementById('storage-journal').textContent='Journal: '+(d.database?.journal_mode??'—');
  document.getElementById('storage-size').textContent=formatStorageBytes(d.database?.size_bytes);
  document.getElementById('storage-wal').textContent='WAL: '+formatStorageBytes(d.database?.wal_size_bytes);
  document.getElementById('reservation-count').textContent=String(d.active_reservations?.count??0);
  document.getElementById('reservation-total').textContent='Rezervované: '+(d.active_reservations?.total_quote_usdc??'0')+' USDC';
  const intents=d.unresolved_order_intents||{};
  document.getElementById('intent-count').textContent=String(intents.total??0);
  document.getElementById('intent-breakdown').textContent='PENDING: '+(intents.pending??0)+' · UNKNOWN: '+(intents.unknown??0);
  msg.textContent='Diagnostika načítaná. Iba čítanie; žiadne objednávky sa neposielajú.';
 }catch(e){msg.textContent='Diagnostiku sa nepodarilo načítať ('+e.message+').';}
}
async function loadRiskSettings(){
 const msg=document.getElementById('settings-message');
 try{
  const r=await fetch('/api/settings/risk',{cache:'no-store'});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const d=await r.json();
  ['capital_usdc','max_order_usdc','max_position_usdc','max_exposure_usdc','max_open_positions'].forEach(k=>{document.getElementById(k).value=d[k]??'';});
  msg.textContent='Načítané uložené limity.';
 }catch(e){msg.textContent='Limity sa nepodarilo načítať.';}
}
async function saveRiskSettings(){
 const msg=document.getElementById('settings-message');
 const keys=['capital_usdc','max_order_usdc','max_position_usdc','max_exposure_usdc','max_open_positions'];
 const payload={}; keys.forEach(k=>payload[k]=document.getElementById(k).value);
 payload.max_open_positions=Number(payload.max_open_positions);
 msg.textContent='Ukladám…';
 try{
  const r=await fetch('/api/settings/risk',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();
  if(!r.ok) throw new Error(d.detail||('HTTP '+r.status));
  keys.forEach(k=>document.getElementById(k).value=d.risk_settings[k]);
  msg.textContent='Limity boli uložené do SQLite. Obchodovanie zostáva vypnuté.';
 }catch(e){msg.textContent=e.message||'Uloženie limitov zlyhalo.';}
}
async function loadTaxArchives(){
 const msg=document.getElementById('archive-message');
 const select=document.getElementById('archive-month');
 try{
  const [taxResponse,movementResponse]=await Promise.all([
   fetch('/api/tax-archives',{cache:'no-store'}),
   fetch('/api/movement-archives',{cache:'no-store'})
  ]);
  if(!taxResponse.ok||!movementResponse.ok) throw new Error('HTTP '+(!taxResponse.ok?taxResponse.status:movementResponse.status));
  const tax=await taxResponse.json(), movements=await movementResponse.json();
  const months=[...new Set([...(tax.archives||[]).map(x=>x.month),...(movements.archives||[]).map(x=>x.month)])].sort().reverse();
  const previous=select.value;
  select.innerHTML='';
  if(!months.length){
   const option=document.createElement('option'); option.value=''; option.textContent='Zatiaľ bez archívov'; select.appendChild(option);
   msg.textContent='Zatiaľ nie sú uložené žiadne mesačné archívy. Vytvoria sa po synchronizácii OKX fillov alebo pohybov.';
   return;
  }
  months.forEach(month=>{const option=document.createElement('option');option.value=month;option.textContent=month;select.appendChild(option);});
  if(months.includes(previous)) select.value=previous;
  msg.textContent='Načítané mesiace: '+months.join(', ');
 }catch(e){msg.textContent='Mesačné archívy sa nepodarilo načítať ('+e.message+').';}
}
function selectedArchiveMonth(){
 const month=document.getElementById('archive-month').value;
 if(!month){document.getElementById('archive-message').textContent='Najprv vyber mesiac s dostupným archívom.';return null;}
 return month;
}
function downloadTaxArchive(){
 const month=selectedArchiveMonth(); if(month) window.location.href='/api/tax-archives/'+encodeURIComponent(month);
}
function downloadMovementArchive(){
 const month=selectedArchiveMonth(); if(month) window.location.href='/api/movement-archives/'+encodeURIComponent(month);
}
async function refreshStatus(){
 const msg=document.getElementById('message'); msg.textContent='Načítavam stav OKX DEMO…';
 try{
  const r=await fetch('/api/status',{cache:'no-store'}); const d=await r.json();
  document.getElementById('api').textContent=d.api_reachable?'ONLINE':'OFFLINE';
  document.getElementById('api').style.color=d.api_reachable?'var(--green)':'var(--amber)';
  document.getElementById('balance').textContent=d.usdc===null?'—':Number(d.usdc).toLocaleString('sk-SK',{maximumFractionDigits:4})+' USDC';
  document.getElementById('available').textContent='Dostupné: '+(d.available_usdc===null?'—':Number(d.available_usdc).toLocaleString('sk-SK',{maximumFractionDigits:4})+' USDC');
  document.getElementById('paircount').textContent=d.pairs_count===null?'—':d.pairs_count;
  document.getElementById('connection').innerHTML='<span class="status-dot" style="background:'+(d.account_connected?'var(--green)':d.api_reachable?'var(--amber)':'#e17b7b')+'"></span>'+(d.account_connected?'DEMO ÚČET PRIPOJENÝ':d.api_reachable?'API DOSTUPNÉ':'BEZ SPOJENIA');
  document.getElementById('latency').textContent=d.latency_ms===null?'':('Odozva '+d.latency_ms+' ms');
  const box=document.getElementById('pairs'); box.innerHTML='';
  if(d.pairs&&d.pairs.length){d.pairs.forEach(p=>{const e=document.createElement('span');e.className='pair';e.textContent=p;box.appendChild(e)});}
  else {box.innerHTML='<span class="hint">Zatiaľ žiadne páry – vyžaduje sa platné DEMO pripojenie.</span>'}
  msg.textContent=d.message;
  document.getElementById('updated').textContent='Aktualizované: '+new Date().toLocaleTimeString('sk-SK');
 }catch(e){msg.textContent='Nepodarilo sa načítať stav dashboardu.';}
}
async function loadAutoTrader(){
 const msg=document.getElementById('auto-message');
 try{
  const r=await fetch('/api/autotrader',{cache:'no-store'});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const d=await r.json();
  const st=document.getElementById('auto-state'), hint=document.getElementById('auto-state-hint');
  st.textContent=d.active?'ON':'OFF'; st.style.color=d.active?'var(--green)':'var(--amber)';
  hint.textContent=d.active?'DEMO auto-trader beží':(d.available?'DEMO auto-trader je vypnutý':'Auto-trader nie je dostupný');
  if(!d.available){document.getElementById('auto-halt').textContent=d.error||'';return;}
  document.getElementById('auto-env').textContent=(d.env_order_execution_enabled&&d.env_auto_trading_enabled)?'POVOLENÉ':'ZAMKNUTÉ';
  const c=d.config||{};
  document.getElementById('auto-config').textContent=(c.instruments||[]).join(', ')+' · '+c.timeframe+' · '+c.order_usdc+' USDC/vstup';
  document.getElementById('auto-switch').textContent=d.switch_on?'ZAPNUTÝ':'VYPNUTÝ';
  document.getElementById('auto-mode').textContent='Režim vstupov: '+d.entry_mode;
  const p=d.pending_order;
  document.getElementById('auto-pending').textContent=p&&p.client_order_id?(p.side.toUpperCase()+' '+p.instrument):'—';
  const ex=Object.keys(d.exits_in_progress||{});
  document.getElementById('auto-exits').textContent='Exity: '+(ex.length?ex.join(', '):'žiadne');
  const lc=d.last_cycle||{};
  document.getElementById('auto-cycle').textContent=String(lc.state||'—').toUpperCase();
  document.getElementById('auto-cycle-time').textContent=lc.at_ms?new Date(lc.at_ms).toLocaleTimeString('sk-SK'):'—';
  const notes=[];
  if(d.halted_reason) notes.push('ZASTAVENÉ: '+d.halted_reason);
  if(lc.error) notes.push('Chyba: '+lc.error);
  if(lc.errors&&Object.keys(lc.errors).length) notes.push(Object.entries(lc.errors).map(([k,v])=>k+': '+v).join(' | '));
  if(d.error) notes.push(d.error);
  document.getElementById('auto-halt').textContent=notes.join(' · ');
 }catch(e){msg.textContent='Stav auto-tradera sa nepodarilo načítať ('+e.message+').';}
}
async function enableAutoTrader(){
 const msg=document.getElementById('auto-message');
 const phrase=prompt('Zapnutie automatického DEMO obchodovania. Napíš presne: BOTKO_DEMO_AUTOTRADING_ON');
 if(phrase===null) return;
 try{
  const r=await fetch('/api/autotrader/enable',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmation:phrase})});
  const d=await r.json();
  if(!r.ok) throw new Error(d.detail||('HTTP '+r.status));
  msg.textContent='Auto DEMO obchodovanie zapnuté.';
 }catch(e){msg.textContent=e.message||'Zapnutie zlyhalo.';}
 loadAutoTrader();
}
async function disableAutoTrader(){
 const msg=document.getElementById('auto-message');
 try{
  const r=await fetch('/api/autotrader/disable',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})});
  const d=await r.json();
  if(!r.ok) throw new Error(d.detail||('HTTP '+r.status));
  msg.textContent='Auto-trader vypnutý. Čakajúca objednávka sa ešte zosúladí, nová sa neodošle.';
 }catch(e){msg.textContent=e.message||'Vypnutie zlyhalo.';}
 loadAutoTrader();
}
setInterval(loadAutoTrader,20000);
loadAutoTrader();
loadRiskSettings();
loadRuntimeStorageDiagnostics();
loadTaxArchives();
refreshStatus();
</script></body></html>"""


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
