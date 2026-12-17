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
import threading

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
from botko_engine.exit_manager import ExitManager, ExitSettings
from botko_engine.position_protection import PositionProtectionService
from botko_engine.candle_replay import confirmed_candles_after_entry
from botko_engine.exit_order_coordinator import ExitOrderCoordinator
from botko_engine.scanner import TopLiquidityScanner
from botko_engine.risk import RiskLimits, RiskManager
from botko_engine.strategy_execution import StrategyExecutionCoordinator

_runtime_status: dict[str, Any] = {
    "engine_running": False, "last_cycle_ms": None, "last_error": None,
    "account_connected": False, "api_reachable": False, "pairs_count": None, "pairs": [],
    "usdc": None, "available_usdc": None, "latency_ms": None,
    "last_accounting_sync_ms": None, "accounting_error": None,
    "fills_inserted": 0, "movements_inserted": 0,
    "protection_open_positions": 0, "protection_protected_positions": 0,
    "protection_exit_signals": 0, "protection_last_update_ms": None,
    "protection_error": None, "protection_exit_order_status": "DISABLED",
    "pending_order_intents": 0, "last_order_intent_reconcile_ms": None,
    "order_intent_reconcile_error": None,
    "scanner_pairs": [], "scanner_last_update_ms": None, "scanner_error": None,
    "strategy_signals": [], "strategy_execution_last_update_ms": None,
    "strategy_execution_error": None, "strategy_execution_mode": "MONITOR_ONLY",
}
_order_service: OrderService | None = None
_strategy: Apex612Strategy | None = None
_position_protection: PositionProtectionService | None = None
_exit_order_coordinator: ExitOrderCoordinator | None = None
_scanner: TopLiquidityScanner | None = None
_position_manager: PositionManager | None = None
_risk_manager: RiskManager | None = None
_strategy_executor: StrategyExecutionCoordinator | None = None
_exit_manager: ExitManager | None = None
_strategy_lock = threading.RLock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _order_service, _strategy, _position_protection, _exit_order_coordinator, _scanner
    global _position_manager, _risk_manager, _strategy_executor, _exit_manager
    if _store is not None:
        _position_manager = PositionManager(_store)
    saved_risk = _store.get_strategy_config("botko_risk_settings") if _store is not None else None
    if saved_risk is not None:
        risk_limits = RiskLimits(**saved_risk)
    else:
        risk_limits = RiskLimits(
            max_order_usdc=Decimal(os.getenv("BOTKO_MAX_ORDER_USDC", "100")),
            max_position_usdc=Decimal(os.getenv("BOTKO_MAX_POSITION_USDC", "250")),
            max_total_exposure_usdc=Decimal(os.getenv("BOTKO_MAX_TOTAL_EXPOSURE_USDC", "1000")),
            max_open_positions=int(os.getenv("BOTKO_MAX_OPEN_POSITIONS", "4")),
            risk_per_trade_pct=Decimal(os.getenv("BOTKO_RISK_PER_TRADE_PCT", "1")),
            usdc_reserve_pct=Decimal(os.getenv("BOTKO_USDC_RESERVE_PCT", "1")),
        )
    _risk_manager = RiskManager(risk_limits)
    if _client is not None and _store is not None and _accounting_service is not None:
        _order_service = OrderService(
            _client, _accounting_service, position_manager=_position_manager,
            max_quote_per_order=risk_limits.max_order_usdc,
        )
    saved_exit = _store.get_strategy_config("botko_exit_settings") if _store is not None else None
    if saved_exit is not None:
        _exit_settings = ExitSettings(**saved_exit)
    else:
        _exit_settings = ExitSettings(
            stop_loss_pct=Decimal(os.getenv("BOTKO_STOP_LOSS_PCT", "2.55")),
            break_even_activation_pct=Decimal(os.getenv("BOTKO_BE_ACTIVATION_PCT", "0.5")),
            break_even_reserve_pct=Decimal(os.getenv("BOTKO_BE_RESERVE_PCT", "0.45")),
            trailing_activation_pct=Decimal(os.getenv("BOTKO_TTP_LOCK_PCT", "0.75")),
            trailing_gap_pct=Decimal(os.getenv("BOTKO_TTP_GAP_PCT", "0.35")),
            stop_loss_enabled=os.getenv("BOTKO_STOP_LOSS_ENABLED", "1").strip() == "1",
            break_even_enabled=os.getenv("BOTKO_BE_ENABLED", "1").strip() == "1",
            trailing_enabled=os.getenv("BOTKO_TTP_ENABLED", "1").strip() == "1",
            candle_sl_enabled=os.getenv("BOTKO_CANDLE_SL_ENABLED", "0").strip() == "1",
            candle_sl_lookback=int(os.getenv("BOTKO_CANDLE_SL_LOOKBACK", "2")),
        )
    _exit_manager = ExitManager(_exit_settings)
    if _store is not None and _position_manager is not None:
        _position_protection = PositionProtectionService(_position_manager, _exit_manager, _store)
    if _order_service is not None and _position_protection is not None:
        _exit_order_coordinator = ExitOrderCoordinator(
            protection_service=_position_protection, order_service=_order_service,
        )
    if _client is not None:
        _scanner = TopLiquidityScanner(
            _client, limit=20,
            max_spread_pct=Decimal(os.getenv("BOTKO_SCANNER_MAX_SPREAD_PCT", "1.0")),
        )
        # Each strategy owns its configuration; load APEX settings from persistent storage.
        apex_settings = Apex612Settings()
        if _store is not None:
            saved = _store.get_strategy_config("apex_612_rsi")
            if saved:
                try:
                    candidate = Apex612Settings(**saved)
                    candidate.validate()
                    _validate_apex_levels(candidate)
                    apex_settings = candidate
                except (TypeError, ValueError):
                    _runtime_status["last_error"] = "Uložené APEX nastavenia sú neplatné; používam bezpečné predvolené hodnoty."
        _strategy = Apex612Strategy(
            lambda inst, bar, limit: _client.get_candles(inst, bar, limit),
            apex_settings,
            runtime_store=_store,
        )
        # Inventory is always reconstructed from confirmed fills, never from
        # persisted strategy flags or a previous in-memory position set.
        if _store is not None:
            try:
                restored_positions = _position_manager.get_strategy_positions("apex_612_rsi")
                _strategy.active_positions = {
                    position.base_currency for position in restored_positions if position.is_open
                }
            except Exception as position_exc:
                _runtime_status["last_error"] = (
                    f"Obnova APEX pozícií z účtovnej knihy zlyhala ({type(position_exc).__name__})."
                )
        if (_strategy is not None and _order_service is not None and _position_manager is not None
                and _risk_manager is not None and _client is not None):
            _strategy_executor = StrategyExecutionCoordinator(
                strategy=_strategy, order_service=_order_service, okx_client=_client,
                position_manager=_position_manager, risk_manager=_risk_manager,
                protection_service=_position_protection,
                exit_order_coordinator=_exit_order_coordinator,
                stop_loss_pct=_exit_manager.settings.stop_loss_pct,
            )
    task = asyncio.create_task(engine_monitor_loop())
    accounting_task = asyncio.create_task(accounting_reconciliation_loop())
    protection_task = asyncio.create_task(position_protection_loop())
    scanner_task = asyncio.create_task(scanner_loop())
    strategy_task = asyncio.create_task(strategy_execution_loop())
    try:
        yield
    finally:
        task.cancel()
        accounting_task.cancel()
        protection_task.cancel()
        scanner_task.cancel()
        strategy_task.cancel()
        await asyncio.gather(task, accounting_task, protection_task, scanner_task, strategy_task, return_exceptions=True)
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
        _accounting_service = AccountingService(_client, _store)
    except Exception as store_exc:
        _store_error = type(store_exc).__name__
except Exception as exc:
    _client_error = str(exc)


class OrderReconcileRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    client_order_id: str = Field(min_length=1, max_length=32)
    confirmation: str = Field(min_length=8, max_length=80)


class StrategyEvalRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    timeframe: str = Field(default="15m", pattern="^(3m|5m|8m|10m|15m|30m|1H|2H|4H|1h|2h|4h)$")


class ApexRSIConfigRequest(BaseModel):
    rsi_enabled: bool = True
    rsi_len: int = Field(default=14, ge=2, le=100)
    rsi_buy1_enabled: bool = True
    rsi_buy1_level: float = Field(default=35.0, ge=0, le=100)
    rsi_buy2_enabled: bool = True
    rsi_buy2_level: float = Field(default=40.0, ge=0, le=100)
    rsi_buy3_enabled: bool = True
    rsi_buy3_level: float = Field(default=52.0, ge=0, le=100)
    rsi_sell_level: float = Field(default=70.0, ge=0, le=100)
    rsi_only_confirmed: bool = True
    rsi_sell_exit_enabled: bool = True
    candle_type: str = Field(default="normal", pattern="^(normal|heikin_ashi)$")
    rsi_smooth_enabled: bool = True
    rsi_smooth_type: str = Field(default="SMA", pattern="^(SMA|EMA|RMA)$")
    rsi_smooth_len: int = Field(default=3, ge=1, le=30)
    require_fresh_buy_after_exit: bool = True
    reentry_cooldown_sec: float = Field(default=120.0, ge=0, le=86400)
    rsi_15m_filter_enabled: bool = True
    fib_filter_enabled: bool = False
    fib_pivot_len: int = Field(default=2, ge=1, le=10)
    fib_selected_level: str = Field(default="0.786", pattern="^(0\\.50|0\\.618|0\\.786|1\\.272)$")
    hma_enabled: bool = False
    hma_period: int = Field(default=65, ge=2, le=200)


class ExitSettingsRequest(BaseModel):
    stop_loss_enabled: bool = True
    stop_loss_pct: Decimal = Field(default=Decimal("2.55"), gt=0, le=50)
    candle_sl_enabled: bool = False
    candle_sl_lookback: int = Field(default=2, ge=1, le=3)
    break_even_enabled: bool = True
    break_even_activation_pct: Decimal = Field(default=Decimal("0.5"), gt=0, le=50)
    break_even_reserve_pct: Decimal = Field(default=Decimal("0.45"), ge=0, le=50)
    trailing_enabled: bool = True
    trailing_activation_pct: Decimal = Field(default=Decimal("0.75"), gt=0, le=50)
    trailing_gap_pct: Decimal = Field(default=Decimal("0.35"), gt=0, le=50)


class RiskSettingsRequest(BaseModel):
    max_order_usdc: Decimal = Field(default=Decimal("100"), gt=0, le=10000)
    max_position_usdc: Decimal = Field(default=Decimal("250"), gt=0, le=50000)
    max_total_exposure_usdc: Decimal = Field(default=Decimal("1000"), gt=0, le=100000)
    max_open_positions: int = Field(default=4, ge=1, le=20)
    risk_per_trade_pct: Decimal = Field(default=Decimal("1"), ge=0, le=10)
    usdc_reserve_pct: Decimal = Field(default=Decimal("1"), ge=0, lt=50)


def _risk_settings_payload(limits: RiskLimits) -> dict[str, Any]:
    return {
        "max_order_usdc": str(limits.max_order_usdc),
        "max_position_usdc": str(limits.max_position_usdc),
        "max_total_exposure_usdc": str(limits.max_total_exposure_usdc),
        "max_open_positions": limits.max_open_positions,
        "risk_per_trade_pct": str(limits.risk_per_trade_pct),
        "usdc_reserve_pct": str(limits.usdc_reserve_pct),
    }


def _exit_settings_payload(settings: ExitSettings) -> dict[str, Any]:
    return {
        "stop_loss_enabled": settings.stop_loss_enabled,
        "stop_loss_pct": str(settings.stop_loss_pct),
        "candle_sl_enabled": settings.candle_sl_enabled,
        "candle_sl_lookback": settings.candle_sl_lookback,
        "break_even_enabled": settings.break_even_enabled,
        "break_even_activation_pct": str(settings.break_even_activation_pct),
        "break_even_reserve_pct": str(settings.break_even_reserve_pct),
        "trailing_enabled": settings.trailing_enabled,
        "trailing_activation_pct": str(settings.trailing_activation_pct),
        "trailing_gap_pct": str(settings.trailing_gap_pct),
    }


class OrderRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    side: str = Field(pattern="^(BUY|SELL|buy|sell)$")
    size: str = Field(min_length=1, max_length=40)
    price: str = Field(min_length=1, max_length=40)
    confirmation: str = Field(min_length=8, max_length=80)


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
                if _order_service is not None:
                    try:
                        pending_results = await asyncio.to_thread(_order_service.reconcile_pending_intents)
                        _runtime_status["pending_order_intents"] = len(
                            _store.list_unresolved_order_intents()
                        )
                        _runtime_status["last_order_intent_reconcile_ms"] = int(time.time() * 1000)
                        _runtime_status["order_intent_reconcile_error"] = None
                    except Exception as reconcile_exc:
                        _runtime_status["order_intent_reconcile_error"] = (
                            f"{type(reconcile_exc).__name__}: {reconcile_exc}"
                        )
                        _runtime_status["pending_order_intents"] = len(
                            _store.list_unresolved_order_intents()
                        )
            _runtime_status["last_error"] = None if _runtime_status["account_connected"] else (
                "OKX API dostupné, ale účet/údaje nie sú pripravené." if health.get("ok") else health.get("message")
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["last_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["account_connected"] = False
        _runtime_status["last_cycle_ms"] = int(time.time() * 1000)
        await asyncio.sleep(30)


async def accounting_reconciliation_loop() -> None:
    """Initial 90-day backfill, then rolling 7-day overlap every 15 minutes."""
    first_run = True
    while True:
        try:
            if (_accounting_service is not None and _client is not None
                    and all((_client.settings.api_key, _client.settings.secret, _client.settings.passphrase))):
                days = 90 if first_run else 7
                fills = await asyncio.to_thread(_accounting_service.sync_recent_fills, days)
                if not fills.get("complete", False):
                    raise RuntimeError("Niektoré OKX objednávky sa nepodarilo zosúladiť; opakujem úplnú synchronizáciu.")
                movements = await asyncio.to_thread(_accounting_service.sync_account_movements, days)
                _runtime_status["fills_inserted"] = int(fills.get("fills_inserted", 0))
                _runtime_status["movements_inserted"] = int(movements.get("inserted", 0))
                _runtime_status["accounting_error"] = None
                _runtime_status["last_accounting_sync_ms"] = int(time.time() * 1000)
                first_run = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["accounting_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["last_accounting_sync_ms"] = int(time.time() * 1000)
        await asyncio.sleep(900)


async def scanner_loop() -> None:
    """Refresh the read-only TOP 20 liquidity list from account-enabled EEA SPOT/USDC pairs."""
    while True:
        try:
            if _scanner is not None and _runtime_status.get("account_connected"):
                rows = await asyncio.to_thread(_scanner.scan)
                _runtime_status["scanner_pairs"] = [
                    {**row, "quote_volume_24h_usdc": str(row["quote_volume_24h_usdc"]),
                     "last_price": str(row["last_price"]), "bid_price": str(row["bid_price"]),
                     "ask_price": str(row["ask_price"]),
                     "spread_pct": str(row["spread_pct"])}
                    for row in rows
                ]
                _runtime_status["scanner_last_update_ms"] = int(time.time() * 1000)
                _runtime_status["scanner_error"] = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["scanner_error"] = f"{type(exc).__name__}: {exc}"
        await asyncio.sleep(60)


def _accounting_ready() -> bool:
    """Fail closed until the account, fill/movement sync and order intents are reconciled."""
    if not _runtime_status.get("account_connected"):
        return False
    last_sync = _runtime_status.get("last_accounting_sync_ms")
    if isinstance(last_sync, bool) or not isinstance(last_sync, int) or last_sync <= 0:
        return False
    now_ms = int(time.time() * 1000)
    age_ms = now_ms - last_sync
    if age_ms < 0 or age_ms > 30 * 60 * 1000:
        return False
    if _runtime_status.get("accounting_error"):
        return False
    if _runtime_status.get("order_intent_reconcile_error"):
        return False
    if int(_runtime_status.get("pending_order_intents") or 0) > 0:
        return False
    if _store is None:
        return False
    try:
        # Do not rely solely on the periodic dashboard cache at process startup.
        if _store.list_unresolved_order_intents():
            return False
    except Exception:
        return False
    return True


async def position_protection_loop() -> None:
    """Replay confirmed 15m candles for APEX-owned DEMO inventory only.

    Initial stop state is persisted immediately from the confirmed opening fill.
    Missing candle history blocks protection rather than silently skipping a stop.
    Protective SELL remains separately gated and disabled by default.
    """
    strategy_id = "apex_612_rsi"
    interval_ms = 15 * 60 * 1000
    while True:
        try:
            if (_position_protection is None or _client is None or _store is None
                    or not _runtime_status.get("account_connected")):
                await asyncio.sleep(30)
                continue
            if not _accounting_ready():
                _runtime_status["protection_error"] = (
                    "Fill/movement accounting or order-intent reconciliation is not ready; "
                    "protective order processing is paused."
                )
                _runtime_status["protection_last_update_ms"] = int(time.time() * 1000)
                await asyncio.sleep(30)
                continue

            positions = await asyncio.to_thread(
                _position_protection.positions.get_strategy_positions, strategy_id
            )
            open_count = 0
            protected_count = 0
            exit_count = 0
            blocked_count = 0

            for position in positions:
                if not position.is_open:
                    continue
                open_count += 1
                pair = position.instrument
                await asyncio.to_thread(
                    _client.require_account_allowed_usdc_spot_pair, pair
                )

                reconciliation = await asyncio.to_thread(
                    _position_protection.reconcile, pair, strategy_id=strategy_id
                )
                if reconciliation.status == "INITIALIZATION_REQUIRED":
                    entry_ts = await asyncio.to_thread(
                        _position_protection.positions.get_strategy_position_entry_timestamp_ms,
                        strategy_id, pair,
                    )
                    if entry_ts is None:
                        blocked_count += 1
                        continue
                    candle_payload = None
                    if _position_protection.exits.settings.candle_sl_enabled:
                        try:
                            candle_payload = await asyncio.to_thread(
                                _client.get_candles, pair, "15m", 50,
                            )
                        except Exception:
                            candle_payload = None
                    reconciliation = await asyncio.to_thread(
                        _position_protection.initialize_for_position,
                        pair, strategy_id=strategy_id, entry_timestamp_ms=entry_ts,
                        interval_ms=interval_ms, updated_at_ms=int(time.time() * 1000),
                        candle_payload=candle_payload,
                        candle_type=getattr(_strategy.settings, "candle_type", "normal"),
                    )
                if reconciliation.status == "BLOCKED":
                    blocked_count += 1
                    continue
                if reconciliation.status == "EXIT_SIGNAL_PENDING":
                    exit_count += 1
                    if (_exit_order_coordinator is not None
                            and os.getenv("BOTKO_PROTECTIVE_EXIT_ENABLED", "0").strip() == "1"):
                        exit_result = await asyncio.to_thread(
                            _exit_order_coordinator.execute_pending_exit,
                            instrument=pair, strategy_id=strategy_id,
                        )
                        _runtime_status["protection_exit_order_status"] = exit_result.status
                    else:
                        _runtime_status["protection_exit_order_status"] = "DISABLED"
                    continue

                entry_ts = await asyncio.to_thread(
                    _position_protection.positions.get_strategy_position_entry_timestamp_ms,
                    strategy_id, pair,
                )
                if entry_ts is None:
                    blocked_count += 1
                    continue

                state = await asyncio.to_thread(_store.get_exit_state, strategy_id, pair)
                last_processed_ts = int(state["last_candle_ts"]) if state else None
                payload = await asyncio.to_thread(
                    _client.get_candles, pair, "15m", 300
                )
                candles = confirmed_candles_after_entry(
                    payload,
                    entry_timestamp_ms=entry_ts,
                    last_processed_timestamp_ms=last_processed_ts,
                    interval_ms=interval_ms,
                )

                if not candles and reconciliation.status == "RESTORED":
                    protected_count += 1
                for candle in candles:
                    result = await asyncio.to_thread(
                        _position_protection.process_confirmed_candle,
                        instrument=pair,
                        candle=candle,
                        updated_at_ms=int(time.time() * 1000),
                        strategy_id=strategy_id,
                    )
                    if result.status in {"PROTECTED", "NO_NEW_CANDLE"}:
                        protected_count += 1
                    elif result.status == "EXIT_SIGNAL":
                        exit_count += 1
                        if (_exit_order_coordinator is not None
                                and os.getenv("BOTKO_PROTECTIVE_EXIT_ENABLED", "0").strip() == "1"):
                            exit_result = await asyncio.to_thread(
                                _exit_order_coordinator.execute_pending_exit,
                                instrument=pair, strategy_id=strategy_id,
                            )
                            _runtime_status["protection_exit_order_status"] = exit_result.status
                        else:
                            _runtime_status["protection_exit_order_status"] = "DISABLED"
                        break
                    elif result.status in {"BLOCKED", "UNPROTECTED"}:
                        blocked_count += 1
                        break

            _runtime_status["protection_open_positions"] = open_count
            _runtime_status["protection_protected_positions"] = protected_count
            _runtime_status["protection_exit_signals"] = exit_count
            _runtime_status["protection_blocked_positions"] = blocked_count
            _runtime_status["protection_last_update_ms"] = int(time.time() * 1000)
            _runtime_status["protection_error"] = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["protection_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["protection_last_update_ms"] = int(time.time() * 1000)
        await asyncio.sleep(30)


def _run_strategy_execution_locked(instruments: list[str], execution_enabled: bool) -> list[dict]:
    """Serialize strategy state changes, settings updates and DEMO order decisions."""
    with _strategy_lock:
        if _strategy_executor is None:
            return []
        return _strategy_executor.run_once(
            instruments, timeframe="15m", execution_enabled=execution_enabled,
        )


async def strategy_execution_loop() -> None:
    """Evaluate TOP 20 and open positions; order submission requires three explicit DEMO gates."""
    while True:
        try:
            if (_strategy_executor is not None and _position_manager is not None
                    and _runtime_status.get("account_connected")):
                now_ms = int(time.time() * 1000)
                scanner_ts = _runtime_status.get("scanner_last_update_ms")
                scanner_fresh = (
                    isinstance(scanner_ts, int) and 0 <= now_ms - scanner_ts <= 120_000
                )
                instruments = set()
                if scanner_fresh:
                    instruments.update(
                        str(row.get("instrument") or "")
                        for row in (_runtime_status.get("scanner_pairs") or [])
                        if isinstance(row, dict)
                    )
                open_positions = await asyncio.to_thread(
                    _position_manager.get_strategy_positions, "apex_612_rsi"
                )
                instruments.update(p.instrument for p in open_positions if p.is_open)
                gates_requested = all(
                    os.getenv(name, "0").strip() == "1"
                    for name in (
                        "BOTKO_AUTO_TRADING_ENABLED",
                        "BOTKO_ORDER_EXECUTION_ENABLED",
                        "BOTKO_PROTECTIVE_EXIT_ENABLED",
                    )
                )
                accounting_ready = _accounting_ready()
                protection_ready = (
                    _position_protection is not None and _exit_order_coordinator is not None
                )
                initial_stop_ready = (
                    _exit_manager is not None and (
                        _exit_manager.settings.stop_loss_enabled
                        or _exit_manager.settings.candle_sl_enabled
                    )
                )
                enabled = gates_requested and accounting_ready and protection_ready and initial_stop_ready
                _runtime_status["strategy_execution_mode"] = (
                    "AUTO_DEMO" if enabled else
                    "BLOCKED_ACCOUNTING_NOT_READY" if gates_requested and not accounting_ready else
                    "BLOCKED_PROTECTION_NOT_READY" if gates_requested and not protection_ready else
                    "BLOCKED_NO_INITIAL_STOP" if gates_requested and not initial_stop_ready else
                    "MONITOR_ONLY"
                )
                if instruments:
                    results = await asyncio.to_thread(
                        _run_strategy_execution_locked, sorted(instruments), enabled
                    )
                else:
                    results = []
                _runtime_status["strategy_signals"] = [
                    {
                        "instrument": row.get("instrument"),
                        "signal": (row.get("signal") or {}).get("signal"),
                        "buy_zone": (row.get("signal") or {}).get("buy_zone"),
                        "sell_reason": (row.get("signal") or {}).get("sell_reason"),
                        "price": (row.get("signal") or {}).get("price"),
                        "rsi": (row.get("signal") or {}).get("rsi"),
                        "action": row.get("action"),
                        "error": row.get("error"),
                    }
                    for row in results
                ]
                _runtime_status["strategy_execution_last_update_ms"] = now_ms
                _runtime_status["strategy_execution_error"] = None
            else:
                _runtime_status["strategy_execution_mode"] = "MONITOR_ONLY"
                _runtime_status["strategy_signals"] = []
                _runtime_status["strategy_execution_error"] = (
                    "OKX DEMO account is not connected; no current strategy evaluation is available."
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["strategy_execution_error"] = f"{type(exc).__name__}: {exc}"
            _runtime_status["strategy_execution_last_update_ms"] = int(time.time() * 1000)
        await asyncio.sleep(15)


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
    protective_exit_enabled = os.getenv("BOTKO_PROTECTIVE_EXIT_ENABLED", "0").strip() == "1"
    auto_requested = all(os.getenv(name, "0").strip() == "1" for name in (
        "BOTKO_AUTO_TRADING_ENABLED", "BOTKO_ORDER_EXECUTION_ENABLED",
        "BOTKO_PROTECTIVE_EXIT_ENABLED",
    ))
    initial_stop_ready = (
        _exit_manager is not None and (
            _exit_manager.settings.stop_loss_enabled or _exit_manager.settings.candle_sl_enabled
        )
    )
    auto_enabled = (
        auto_requested and _accounting_ready() and initial_stop_ready
        and _strategy is not None and _strategy_executor is not None
        and _order_service is not None and _position_protection is not None
        and _exit_order_coordinator is not None
    )
    return {
        "engine": "BOTKO ENGINE", "mode": "DEMO", "region": "EEA",
        "trading_enabled": auto_enabled, "strategy": "APEX 6.12 RSI 3 ZONES",
        "strategy_connected": _strategy is not None,
        "strategy_execution": "AUTO_DEMO" if auto_enabled else "MONITOR_ONLY",
        "strategy_execution_mode": _runtime_status.get("strategy_execution_mode", "MONITOR_ONLY"),
        "strategy_execution_last_update_ms": _runtime_status.get("strategy_execution_last_update_ms"),
        "strategy_execution_error": _runtime_status.get("strategy_execution_error"),
        "strategy_signals": list(_runtime_status.get("strategy_signals") or []),
        "position_protection_mode": "AUTO_EXIT_DEMO" if protective_exit_enabled and _accounting_ready() and _position_protection is not None and _exit_order_coordinator is not None else "MONITOR_ONLY",
        "exit_order_submission": "ENABLED_DEMO" if protective_exit_enabled and _accounting_ready() and _position_protection is not None and _exit_order_coordinator is not None else "DISABLED",
        "pending_order_intents": _runtime_status.get("pending_order_intents", 0),
        "last_order_intent_reconcile_ms": _runtime_status.get("last_order_intent_reconcile_ms"),
        "order_intent_reconcile_error": _runtime_status.get("order_intent_reconcile_error"),
        "engine_running": bool(_runtime_status.get("engine_running")),
        "account_connected": bool(_runtime_status.get("account_connected")),
        "api_reachable": bool(_runtime_status.get("api_reachable")),
        "latency_ms": _runtime_status.get("latency_ms"),
        "usdc": _runtime_status.get("usdc"),
        "available_usdc": _runtime_status.get("available_usdc"),
        "pairs_count": _runtime_status.get("pairs_count"),
        "pairs": list(_runtime_status.get("pairs") or []),
        "scanner_top20": list(_runtime_status.get("scanner_pairs") or []),
        "scanner_last_update_ms": _runtime_status.get("scanner_last_update_ms"),
        "scanner_error": _runtime_status.get("scanner_error"),
        "message": message,
        "accounting_storage_ready": _store is not None,
        "last_cycle_ms": _runtime_status.get("last_cycle_ms"),
        "last_error": _runtime_status.get("last_error"),
        "order_execution_enabled": os.getenv("BOTKO_ORDER_EXECUTION_ENABLED", "0").strip() == "1",
        "accounting_ready": _accounting_ready(),
        "last_accounting_sync_ms": _runtime_status.get("last_accounting_sync_ms"),
        "accounting_error": _runtime_status.get("accounting_error"),
        "fills_inserted": _runtime_status.get("fills_inserted", 0),
        "movements_inserted": _runtime_status.get("movements_inserted", 0),
        "protection_open_positions": _runtime_status.get("protection_open_positions", 0),
        "protection_protected_positions": _runtime_status.get("protection_protected_positions", 0),
        "protection_exit_signals": _runtime_status.get("protection_exit_signals", 0),
        "protection_exit_order_status": _runtime_status.get("protection_exit_order_status", "DISABLED"),
        "protection_blocked_positions": _runtime_status.get("protection_blocked_positions", 0),
        "protection_last_update_ms": _runtime_status.get("protection_last_update_ms"),
        "protection_error": _runtime_status.get("protection_error"),
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(_: str = Depends(require_dashboard_auth)) -> str:
    return PAGE


def _validate_apex_levels(settings: Apex612Settings) -> None:
    levels = [settings.rsi_buy1_level, settings.rsi_buy2_level, settings.rsi_buy3_level, settings.rsi_sell_level]
    if not (levels[0] < levels[1] < levels[2] < levels[3]):
        raise ValueError("RSI hladiny musia byť v poradí BUY1 < BUY2 < BUY3 < SELL.")


def _apex_settings_payload(settings: Apex612Settings) -> dict[str, Any]:
    return {
        "rsi_enabled": settings.rsi_enabled,
        "rsi_len": settings.rsi_len,
        "rsi_buy1_enabled": settings.rsi_buy1_enabled,
        "rsi_buy1_level": settings.rsi_buy1_level,
        "rsi_buy2_enabled": settings.rsi_buy2_enabled,
        "rsi_buy2_level": settings.rsi_buy2_level,
        "rsi_buy3_enabled": settings.rsi_buy3_enabled,
        "rsi_buy3_level": settings.rsi_buy3_level,
        "rsi_sell_level": settings.rsi_sell_level,
        "rsi_only_confirmed": settings.rsi_only_confirmed,
        "rsi_sell_exit_enabled": settings.rsi_sell_exit_enabled,
        "candle_type": settings.candle_type,
        "rsi_smooth_enabled": settings.rsi_smooth_enabled,
        "rsi_smooth_type": settings.rsi_smooth_type,
        "rsi_smooth_len": settings.rsi_smooth_len,
        "require_fresh_buy_after_exit": settings.require_fresh_buy_after_exit,
        "reentry_cooldown_sec": settings.reentry_cooldown_sec,
        "rsi_15m_filter_enabled": settings.rsi_15m_filter_enabled,
        "fib_filter_enabled": settings.fib_filter_enabled,
        "fib_pivot_len": settings.fib_pivot_len,
        "fib_selected_level": settings.fib_selected_level,
        "hma_enabled": settings.hma_enabled,
        "hma_period": settings.hma_period,
    }


@app.get("/api/strategies")
def list_strategies(_: str = Depends(require_dashboard_auth)):
    enabled = bool(_strategy is not None and _strategy.settings.rsi_enabled)
    return {
        "active_strategy": "apex_612_rsi" if enabled else None,
        "strategies": [
            {"id": "apex_612_rsi", "name": "APEX 6.12 RSI – 3 zóny",
             "available": True, "enabled": enabled},
        ],
    }


@app.get("/api/strategies/apex_612_rsi/settings")
def get_apex_settings(_: str = Depends(require_dashboard_auth)):
    if _strategy is None:
        raise HTTPException(status_code=503, detail="APEX stratégia nie je inicializovaná.")
    saved = _store.get_strategy_config("apex_612_rsi") if _store is not None else None
    return {"strategy_id": "apex_612_rsi", "saved": saved is not None,
            "settings": _apex_settings_payload(_strategy.settings)}


@app.put("/api/strategies/apex_612_rsi/settings")
def update_apex_settings(payload: ApexRSIConfigRequest, _: str = Depends(require_dashboard_auth)):
    global _strategy
    if _strategy is None:
        raise HTTPException(status_code=503, detail="APEX stratégia nie je inicializovaná.")
    if _store is None:
        raise HTTPException(status_code=503, detail="Trvalé úložisko nastavení nie je dostupné.")
    try:
        candidate = Apex612Settings(**payload.model_dump())
        candidate.validate()
        _validate_apex_levels(candidate)
        _store.save_strategy_config("apex_612_rsi", _apex_settings_payload(candidate), int(time.time() * 1000))
        with _strategy_lock:
            _strategy.settings = candidate
        return {"status": "saved", "strategy_id": "apex_612_rsi",
                "settings": _apex_settings_payload(candidate)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _evaluate_apex_strategy_locked(instrument: str, timeframe: str) -> dict[str, Any]:
    """Run strategy evaluation while holding the same thread lock used by settings updates."""
    with _strategy_lock:
        if _strategy is None:
            raise RuntimeError("APEX stratégia nie je inicializovaná.")
        if _store is not None:
            # Pull fill-confirmed strategy cooldown/re-entry state after any
            # background accounting reconciliation, then rebuild inventory.
            _strategy.refresh_runtime_state(instrument)
            positions = PositionManager(_store).get_strategy_positions("apex_612_rsi")
            _strategy.active_positions = {
                position.base_currency for position in positions if position.is_open
            }
        return _strategy.evaluate(instrument, timeframe)


@app.get("/api/risk/settings")
def get_risk_settings(_: str = Depends(require_dashboard_auth)):
    if _risk_manager is None:
        raise HTTPException(status_code=503, detail="RiskManager nie je inicializovaný.")
    saved = _store.get_strategy_config("botko_risk_settings") if _store is not None else None
    return {"saved": saved is not None, "settings": _risk_settings_payload(_risk_manager.limits)}


@app.put("/api/risk/settings")
def update_risk_settings(payload: RiskSettingsRequest, _: str = Depends(require_dashboard_auth)):
    if _risk_manager is None or _store is None:
        raise HTTPException(status_code=503, detail="Trvalé úložisko risk nastavení nie je dostupné.")
    try:
        candidate = RiskLimits(**payload.model_dump())
        with _strategy_lock:
            _store.save_strategy_config(
                "botko_risk_settings", _risk_settings_payload(candidate),
                int(time.time() * 1000),
            )
            _risk_manager.limits = candidate
            if _order_service is not None:
                _order_service.max_quote_per_order = candidate.max_order_usdc
        return {
            "status": "saved",
            "settings": _risk_settings_payload(candidate),
            "note": "Limity sa uplatnia na budúce objednávky; existujúce pozície sa automaticky nezatvárajú.",
        }
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/exit/settings")
def get_exit_settings(_: str = Depends(require_dashboard_auth)):
    if _exit_manager is None:
        raise HTTPException(status_code=503, detail="Ochranný modul nie je inicializovaný.")
    saved = _store.get_strategy_config("botko_exit_settings") if _store is not None else None
    return {
        "saved": saved is not None,
        "settings": _exit_settings_payload(_exit_manager.settings),
    }


@app.put("/api/exit/settings")
def update_exit_settings(payload: ExitSettingsRequest, _: str = Depends(require_dashboard_auth)):
    if _exit_manager is None or _store is None:
        raise HTTPException(status_code=503, detail="Trvalé úložisko ochranných nastavení nie je dostupné.")
    try:
        candidate = ExitSettings(**payload.model_dump())
        with _strategy_lock:
            _store.save_strategy_config(
                "botko_exit_settings", _exit_settings_payload(candidate),
                int(time.time() * 1000),
            )
            _exit_manager.settings = candidate
        return {"status": "saved", "settings": _exit_settings_payload(candidate)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/strategy/evaluate")
async def evaluate_apex_strategy(payload: StrategyEvalRequest, _: str = Depends(require_dashboard_auth)):
    """Read-only strategy preview. This endpoint never submits an order."""
    if _strategy is None or _client is None:
        raise HTTPException(status_code=503, detail="APEX stratégia alebo OKX klient nie je pripravený.")
    try:
        instrument = _client.require_account_allowed_usdc_spot_pair(payload.instrument)
        result = await asyncio.to_thread(
            _evaluate_apex_strategy_locked, instrument, payload.timeframe.lower()
        )
        return JSONResponse({**result, "mode": "DEMO", "order_submitted": False,
                             "execution_enabled": False}, headers={"Cache-Control": "no-store"})
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Vyhodnotenie stratégie zlyhalo ({type(exc).__name__}).") from exc


@app.get("/api/scanner/top20")
def api_scanner_top20(_: str = Depends(require_dashboard_auth)):
    return JSONResponse(
        {"mode": "DEMO", "ranking": "OKX 24h quote volume",
         "updated_at_ms": _runtime_status.get("scanner_last_update_ms"),
         "error": _runtime_status.get("scanner_error"),
         "pairs": list(_runtime_status.get("scanner_pairs") or [])},
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


@app.get("/api/status")
def api_status(_: str = Depends(require_dashboard_auth)):
    return JSONResponse(
        snapshot(),
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


@app.get("/api/account/fee-profile")
def get_account_fee_profile(instrument: str = "BTC-USDC", _: str = Depends(require_dashboard_auth)):
    """Read-only OKX DEMO account fee settings for one allowed SPOT/USDC pair."""
    if _client is None:
        raise HTTPException(status_code=503, detail="OKX DEMO klient nie je inicializovaný.")
    normalized = str(instrument or "").strip().upper()
    if not normalized or len(normalized) > 32:
        raise HTTPException(status_code=400, detail="Neplatný instrument.")
    try:
        profile = _client.get_spot_fee_profile(normalized)
        return JSONResponse(
            profile,
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )
    except (ValueError, ConfigurationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"OKX DEMO fee profil sa nepodarilo bezpečne načítať ({type(exc).__name__}).",
        ) from exc


@app.post("/api/orders")
def submit_demo_order(payload: OrderRequest, _: str = Depends(require_dashboard_auth)):
    if os.getenv("BOTKO_ORDER_EXECUTION_ENABLED", "0").strip() != "1":
        raise HTTPException(status_code=423, detail="Zadávanie objednávok je vypnuté. Najprv dokončíme DEMO overenie a vedome ho povolíme.")
    if not _accounting_ready():
        raise HTTPException(status_code=423, detail="Objednávka je zablokovaná, kým sa nedokončí čerstvá synchronizácia účtovníctva a order intentov.")
    if payload.confirmation != "BOTKO_DEMO_ORDER_CONFIRM":
        raise HTTPException(status_code=400, detail="Chýba presný potvrdzovací reťazec DEMO objednávky.")
    if _order_service is None:
        raise HTTPException(status_code=503, detail="Order service nie je inicializovaný.")
    if _risk_manager is None or _position_manager is None or _client is None:
        raise HTTPException(status_code=503, detail="Risk alebo account service nie je inicializovaný.")
    try:
        instrument = str(payload.instrument).strip().upper()
        if payload.side == "sell":
            strategy_position = _position_manager.get_strategy_position(
                "apex_612_rsi", instrument,
            )
            if strategy_position.is_open and strategy_position.quantity > 0:
                raise HTTPException(
                    status_code=423,
                    detail="Manuálny SELL je zablokovaný pre RSI-stratégiou spravovanú pozíciu; musí ju uzavrieť ochranný/strategický exit.",
                )
        else:
            if _strategy_executor is None or _exit_manager is None:
                raise HTTPException(status_code=503, detail="Portfolio risk snapshot nie je dostupný.")
            available, equity, current, total, open_count = _strategy_executor._portfolio_snapshot(instrument)
            entry_price = Decimal(str(payload.price))
            candle_payload = None
            if _exit_manager.settings.candle_sl_enabled:
                try:
                    candle_payload = _client.get_candles(instrument, "15m", 50)
                except Exception:
                    candle_payload = None
            candle_type = getattr(getattr(_strategy, "settings", None), "candle_type", "normal")
            initial_stop = _exit_manager.initial_stop_price(
                entry_price=entry_price, candle_payload=candle_payload,
                entry_timestamp_ms=int(time.time() * 1000), candle_type=candle_type,
            )
            if _exit_manager.settings.stop_loss_enabled:
                percent_stop = entry_price * (
                    Decimal("1") - _exit_manager.settings.stop_loss_pct / Decimal("100")
                )
                initial_stop = min(initial_stop, percent_stop) if initial_stop > 0 else percent_stop
            if initial_stop <= 0 or initial_stop >= entry_price:
                raise HTTPException(status_code=423, detail="Manuálny BUY nemá platný počiatočný ochranný stop.")
            decision = _risk_manager.assess_buy(
                instrument=instrument, available_usdc=available, equity_usdc=equity,
                entry_price=entry_price, stop_price=initial_stop,
                current_position_usdc=current, total_exposure_usdc=total,
                open_positions=open_count, instrument_rules=_client.get_instrument_rules(instrument),
            )
            requested_size = Decimal(str(payload.size))
            if requested_size > decision.quantity or requested_size * entry_price > decision.quote_amount:
                raise HTTPException(
                    status_code=400,
                    detail=f"Manuálny BUY prekračuje RiskManager limit. Povolené najviac {decision.quantity} jednotiek ({decision.quote_amount} USDC).",
                )
        result = _order_service.submit_limit_ioc(
            instrument=instrument, side=payload.side, size=payload.size, price=payload.price,
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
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
        content = _accounting_service.export_tax_csv(month)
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
        content = _accounting_service.export_movements_csv(month)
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
.pairs{display:flex;flex-wrap:wrap;gap:8px}.pair{padding:7px 10px;background:#0d1725;border:1px solid #26364d;border-radius:8px;font-size:12px;color:#c5d5e9}.scanner-row{display:flex;justify-content:space-between;gap:12px;padding:8px 10px;background:#0d1725;border:1px solid #26364d;border-radius:8px;font-size:12px}.scanner-row strong{color:var(--cyan)}.scanner-list{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}.signal-list{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}.signal-row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:9px 10px;background:#0d1725;border:1px solid #26364d;border-radius:8px;font-size:12px}.signal-row strong{color:var(--cyan)}.signal-meta{color:var(--muted);font-size:11px}
.notice{color:var(--muted);font-size:13px;margin:0}.notice strong{color:var(--amber)}
.settings-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.field{display:flex;flex-direction:column;gap:6px;color:var(--muted);font-size:12px;font-weight:700}
.field input,.field select{width:100%;padding:10px;background:#0b1421;border:1px solid #31425a;border-radius:8px;color:var(--text);font:inherit}
.checks{display:flex;flex-wrap:wrap;gap:14px;margin:14px 0;color:var(--muted);font-size:13px}
.checks label{display:flex;align-items:center;gap:7px}
.actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:15px}
@media(max-width:850px){.settings-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.bottom{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--muted);font-size:11px;margin-top:18px}
button{border:1px solid #2e6575;background:#12313d;color:#b9f4fa;border-radius:9px;padding:9px 13px;font-weight:700;cursor:pointer}button:hover{background:#194455}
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
<section class="section"><div class="section-head"><h3>SCANNER · TOP 20 LIKVIDNÝCH TOKENOV</h3><span class="tag">24H USDC VOLUME · READ ONLY</span></div><p class="notice" id="scannerUpdated">Čakám na DEMO účet a prvý snapshot OKX trhu.</p><div class="scanner-list" id="scannerTop20"><span class="hint">Scanner ešte nemá údaje.</span></div></section>
<section class="section"><div class="section-head"><h3>STRATEGICKÉ SIGNÁLY · 15M</h3><span class="tag" id="executionMode">MONITOR ONLY</span></div><p class="notice" id="executionUpdated">Čakám na prvé vyhodnotenie TOP 20.</p><div class="signal-list" id="strategySignals"><span class="hint">Zatiaľ bez signálov.</span></div></section>
<section class="grid">
<div class="card"><div class="k">STRATÉGIA</div><div class="v">APEX 6.12</div><div class="hint">RSI 3 zóny · signály only · bez automatických objednávok</div></div>
<div class="card"><div class="k">OBJEDNÁVKY</div><div class="v">DEMO IOC</div><div class="hint">Manuálny modul pripravený, zatiaľ uzamknutý</div></div>
<div class="card"><div class="k">ÚČTOVNÍCTVO</div><div class="v">SQLite</div><div class="hint" id="accountingStatus">Čakám na úplnú synchronizáciu</div></div>
<div class="card"><div class="k">AUTOMATICKÉ OBCHODOVANIE</div><div class="v" id="autoTradingValue" style="color:var(--amber)">MONITOR</div><div class="hint" id="autoTradingHint">Signály sa sledujú; objednávky sú vypnuté</div></div>
</section>
<section class="section">
<div class="section-head"><h3>STRATÉGIA APEX 6.12 RSI · NASTAVENIA</h3><span class="tag" id="strategySaved">NAČÍTAVAM…</span></div>
<p class="notice">Konfigurácia patrí samostatne stratégii APEX 6.12 RSI. Uložené hodnoty sa obnovia po reštarte Botka.</p>
<div class="checks">
<label><input type="checkbox" id="rsi_enabled"> RSI stratégia zapnutá</label>
<label><input type="checkbox" id="rsi_only_confirmed"> Iba potvrdené sviečky</label>
<label><input type="checkbox" id="rsi_sell_exit_enabled"> RSI SELL výstup aktívny</label>
<label><input type="checkbox" id="rsi_smooth_enabled"> RSI smoothing</label>
<label><input type="checkbox" id="require_fresh_buy_after_exit"> Vyžadovať nový BUY po SELL</label>
<label><input type="checkbox" id="rsi_15m_filter_enabled"> 15M filter pre nižšie TF</label>
<label><input type="checkbox" id="rsi_buy1_enabled"> BUY1 aktívny</label>
<label><input type="checkbox" id="rsi_buy2_enabled"> BUY2 aktívny</label>
<label><input type="checkbox" id="rsi_buy3_enabled"> BUY3 aktívny</label>
<label><input type="checkbox" id="fib_filter_enabled"> Fibonacci filter BUY aktívny</label>
<label><input type="checkbox" id="hma_enabled"> HMA trend filter BUY aktívny</label>
</div>
<p class="notice">HMA je voliteľný trendový filter BUY: povolí nákup iba vtedy, keď HMA rastie oproti predchádzajúcej hodnote. Predvolená perióda je 65 a filter je vypnutý. Ak je zapnutý a nie je dosť dát, BUY sa zablokuje.</p>
<p class="notice">Fibonacci je iba dodatočná podmienka k novému RSI BUY signálu. Nákup povolí iba potvrdená sviečka, ktorej close je NAD zvolenou Fib úrovňou. Ak filter BUY zablokuje, Botko čaká na nový RSI BUY signál. Fib 1.272 sa používa iba ako filter BUY, nikdy nie ako automatický Take Profit.</p>
<div class="settings-grid">
<label class="field">RSI dĺžka<input id="rsi_len" type="number" min="2" max="100" step="1"></label>
<label class="field">BUY1 hladina<input id="rsi_buy1_level" type="number" min="0" max="100" step="0.1"></label>
<label class="field">BUY2 hladina<input id="rsi_buy2_level" type="number" min="0" max="100" step="0.1"></label>
<label class="field">BUY3 hladina<input id="rsi_buy3_level" type="number" min="0" max="100" step="0.1"></label>
<label class="field">SELL hladina<input id="rsi_sell_level" type="number" min="0" max="100" step="0.1"></label>
<label class="field">Typ sviečok<select id="candle_type"><option value="normal">Normal</option><option value="heikin_ashi">Heikin Ashi</option></select></label>
<label class="field">RSI smoothing<select id="rsi_smooth_type"><option value="SMA">SMA</option><option value="EMA">EMA</option><option value="RMA">RMA</option></select></label>
<label class="field">Smoothing dĺžka<input id="rsi_smooth_len" type="number" min="1" max="30" step="1"></label>
<label class="field">Pauza po obchode (sekundy)<input id="reentry_cooldown_sec" type="number" min="0" max="86400" step="1"></label>
<label class="field">Fibonacci pivot length<input id="fib_pivot_len" type="number" min="1" max="10" step="1"></label>
<label class="field">HMA dĺžka<input id="hma_period" type="number" min="2" max="200" step="1"></label>
<label class="field">Fib úroveň na potvrdenie BUY<select id="fib_selected_level"><option value="0.50">Fib 0.50</option><option value="0.618">Fib 0.618</option><option value="0.786">Fib 0.786</option><option value="1.272">Fib 1.272 (iba filter BUY, nie TP)</option></select></label>
</div>
<div class="actions"><button id="saveApexSettings" onclick="saveApexSettings()">ULOŽIŤ NASTAVENIA</button><span class="notice" id="settingsMessage" role="status">Zmeny sa použijú až po úspešnom uložení.</span></div>
</section>
<section class="section">
<div class="section-head"><h3>SL · CANDLE WICK · BE · TTP · OCHRANA POZÍCIE</h3><span class="tag" id="exitSettingsSaved">NAČÍTAVAM…</span></div>
<p class="notice">Ochranné nastavenia sa ukladajú samostatne od RSI stratégie. Nový počiatočný SL sa použije pri ďalšom BUY; už otvorené pozície si ponechajú svoj uložený aktívny stop. BE a TTP sa vyhodnocujú na ďalších potvrdených sviečkach.</p>
<div class="checks">
<label><input type="checkbox" id="stop_loss_enabled"> Stop-Loss aktívny</label>
<label><input type="checkbox" id="candle_sl_enabled"> Candle-wick SL aktívny</label>
<label><input type="checkbox" id="break_even_enabled"> Break-Even aktívny</label>
<label><input type="checkbox" id="trailing_enabled"> TTP / Lock aktívny</label>
</div>
<p class="notice">Candle-wick SL je predvolene vypnutý ako v zdrojovom APEX. Ak ho zapneš, použije najnižší wick z posledných potvrdených sviečok; pri chýbajúcej histórii sa použije percentuálny SL, ak je zapnutý.</p>
<div class="settings-grid">
<label class="field">Stop-Loss (%)<input id="stop_loss_pct" type="number" min="0.01" max="50" step="0.01"></label>
<label class="field">Candle-wick lookback<input id="candle_sl_lookback" type="number" min="1" max="3" step="1"></label>
<label class="field">BE aktivácia (%)<input id="break_even_activation_pct" type="number" min="0.01" max="50" step="0.01"></label>
<label class="field">BE rezerva (%)<input id="break_even_reserve_pct" type="number" min="0" max="50" step="0.01"></label>
<label class="field">TTP / Lock aktivácia (%)<input id="trailing_activation_pct" type="number" min="0.01" max="50" step="0.01"></label>
<label class="field">TTP odstup (%)<input id="trailing_gap_pct" type="number" min="0.01" max="50" step="0.01"></label>
</div>
<div class="actions"><button id="saveExitSettings" onclick="saveExitSettings()">ULOŽIŤ OCHRANNÉ NASTAVENIA</button><span class="notice" id="exitSettingsMessage" role="status">Uložené hodnoty sa obnovia po reštarte Botka.</span></div>
</section>
<section class="section">
<div class="section-head"><h3>RISK MANAGER · PORTFÓLIOVÉ LIMITY</h3><span class="tag" id="riskSettingsSaved">NAČÍTAVAM…</span></div>
<p class="notice">Tieto limity chránia nové objednávky. Predvolené hodnoty rešpektujú rozpočet 1 000 USDC a najviac 4 otvorené pozície. Zníženie limitu nezatvorí existujúce pozície; iba zablokuje ďalšie BUY, ak je nový limit už prekročený.</p>
<div class="settings-grid">
<label class="field">Max. jedna objednávka (USDC)<input id="max_order_usdc" type="number" min="0.01" max="10000" step="0.01"></label>
<label class="field">Max. jedna pozícia (USDC)<input id="max_position_usdc" type="number" min="0.01" max="50000" step="0.01"></label>
<label class="field">Celkový rozpočet Botko (USDC)<input id="max_total_exposure_usdc" type="number" min="0.01" max="100000" step="0.01"></label>
<label class="field">Max. paralelných pozícií<input id="max_open_positions" type="number" min="1" max="20" step="1"></label>
<label class="field">Riziko na obchod (% equity)<input id="risk_per_trade_pct" type="number" min="0" max="10" step="0.1"></label>
<label class="field">USDC rezerva (%)<input id="usdc_reserve_pct" type="number" min="0" max="49.9" step="0.1"></label>
</div>
<div class="actions"><button id="saveRiskSettings" onclick="saveRiskSettings()">ULOŽIŤ RISK LIMITY</button><span class="notice" id="riskSettingsMessage" role="status">Limity sa uložia do SQLite a použijú pri ďalšom vyhodnotení.</span></div>
</section>
<section class="section"><div class="section-head"><h3>STAV SYSTÉMU</h3><button onclick="refreshStatus()">OBNOVIŤ ÚDAJE ↻</button></div><p class="notice" id="message">Dashboard je spustený lokálne. Po nastavení DEMO API údajov načíta stav účtu.</p><p class="notice" id="protectionStatus">Ochrana pozícií čaká na synchronizáciu účtovníctva.</p><p class="notice" style="margin-top:12px"><strong>Bezpečnostný režim:</strong> automatická stratégia je vypnutá a manuálne DEMO objednávky zostávajú uzamknuté. API kľúče sa nezobrazujú. Dashboard a API sú chránené prihlasovaním. Na Renderi používaj iba HTTPS.</p></section>
<div class="bottom"><span>BOTKO ENGINE · DEMO ENGINE v1.1</span><span id="updated">Zatiaľ nenačítané</span></div>
</main>
<script>
async function loadRiskSettings(){
 const status=document.getElementById('riskSettingsSaved');
 try{
  const r=await fetch('/api/risk/settings',{cache:'no-store'});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const d=await r.json(); const s=d.settings;
  Object.keys(s).forEach(k=>{const el=document.getElementById(k);if(el)el.value=s[k];});
  status.textContent=d.saved?'ULOŽENÉ V SQLITE':'PREDVOLENÉ HODNOTY';
 }catch(e){status.textContent='NEDOSTUPNÉ';document.getElementById('riskSettingsMessage').textContent='Risk limity sa nepodarilo načítať.';}
}
async function saveRiskSettings(){
 const ids=['max_order_usdc','max_position_usdc','max_total_exposure_usdc','max_open_positions','risk_per_trade_pct','usdc_reserve_pct'];
 const payload={}; ids.forEach(k=>{payload[k]=Number(document.getElementById(k).value);});
 const msg=document.getElementById('riskSettingsMessage'); const btn=document.getElementById('saveRiskSettings');
 btn.disabled=true;msg.textContent='Ukladám risk limity…';
 try{
  const r=await fetch('/api/risk/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();
  if(!r.ok) throw new Error(d.detail||'Uloženie zlyhalo.');
  msg.textContent=d.note||'Risk limity boli uložené do SQLite.';
  document.getElementById('riskSettingsSaved').textContent='ULOŽENÉ V SQLITE';
 }catch(e){msg.textContent=e.message||'Risk limity sa nepodarilo uložiť.';}
 finally{btn.disabled=false;}
}
async function loadExitSettings(){
 const status=document.getElementById('exitSettingsSaved');
 try{
  const r=await fetch('/api/exit/settings',{cache:'no-store'});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const d=await r.json(); const s=d.settings;
  Object.keys(s).forEach(k=>{const el=document.getElementById(k);if(!el)return;if(el.type==='checkbox')el.checked=!!s[k];else el.value=s[k];});
  status.textContent=d.saved?'ULOŽENÉ V SQLITE':'PREDVOLENÉ HODNOTY';
 }catch(e){status.textContent='NEDOSTUPNÉ';document.getElementById('exitSettingsMessage').textContent='Ochranné nastavenia sa nepodarilo načítať.';}
}
async function saveExitSettings(){
 const ids=['stop_loss_enabled','stop_loss_pct','candle_sl_enabled','candle_sl_lookback','break_even_enabled','break_even_activation_pct','break_even_reserve_pct','trailing_enabled','trailing_activation_pct','trailing_gap_pct'];
 const payload={};
 ids.forEach(k=>{const el=document.getElementById(k);payload[k]=el.type==='checkbox'?el.checked:Number(el.value);});
 const msg=document.getElementById('exitSettingsMessage'); const btn=document.getElementById('saveExitSettings');
 btn.disabled=true;msg.textContent='Ukladám ochranné nastavenia…';
 try{
  const r=await fetch('/api/exit/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();
  if(!r.ok) throw new Error(d.detail||'Uloženie zlyhalo.');
  msg.textContent='Ochranné nastavenia boli uložené do SQLite.';
  document.getElementById('exitSettingsSaved').textContent='ULOŽENÉ V SQLITE';
 }catch(e){msg.textContent=e.message||'Ochranné nastavenia sa nepodarilo uložiť.';}
 finally{btn.disabled=false;}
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
  const scanner=document.getElementById('scannerTop20'); scanner.innerHTML=''; scanner.className='scanner-list';
  if(d.scanner_top20&&d.scanner_top20.length){d.scanner_top20.forEach((p,i)=>{const e=document.createElement('div');e.className='scanner-row';const name=document.createElement('strong');name.textContent=(i+1)+'. '+p.instrument;const vol=document.createElement('span');vol.textContent=Number(p.quote_volume_24h_usdc).toLocaleString('sk-SK',{maximumFractionDigits:0})+' USDC · spread '+Number(p.spread_pct).toFixed(2)+'%';e.append(name,vol);scanner.appendChild(e)});document.getElementById('scannerUpdated').textContent='Poradie podľa 24h objemu v USDC · aktualizované '+(d.scanner_last_update_ms?new Date(d.scanner_last_update_ms).toLocaleTimeString('sk-SK'):'—');}
  else {scanner.className='scanner-list hint';scanner.textContent=d.scanner_error?('Scanner chyba: '+d.scanner_error):'Čakám na dostupný TOP 20 zoznam z OKX DEMO účtu.';document.getElementById('scannerUpdated').textContent='Scanner zatiaľ nemá aktuálne dáta.';}
  const autoValue=document.getElementById('autoTradingValue');
  const autoHint=document.getElementById('autoTradingHint');
  autoValue.textContent=d.strategy_execution==='AUTO_DEMO'?'AUTO DEMO':'MONITOR';
  autoValue.style.color=d.strategy_execution==='AUTO_DEMO'?'var(--green)':'var(--amber)';
  autoHint.textContent=d.strategy_execution==='AUTO_DEMO'?'Automatický DEMO cyklus má povolené všetky tri bezpečnostné prepínače.':(d.strategy_execution_mode==='BLOCKED_ACCOUNTING_NOT_READY'?'Objednávky sú blokované do dokončenia synchronizácie účtovníctva.':'Signály sa sledujú; automatické objednávky zostávajú vypnuté.');
  const accountingStatus=document.getElementById('accountingStatus');
  accountingStatus.textContent=d.accounting_ready?'FILL-Y A ORDER INTENTY SYNCHRONIZOVANÉ':'ČAKÁM NA ÚPLNÚ SYNCHRONIZÁCIU';
  accountingStatus.style.color=d.accounting_ready?'var(--green)':'var(--amber)';
  document.getElementById('protectionStatus').textContent='Ochrana pozícií: '+(d.position_protection_mode||'MONITOR_ONLY')+' · otvorené '+(d.protection_open_positions??0)+' · chránené '+(d.protection_protected_positions??0)+' · výstup '+(d.protection_exit_order_status||'DISABLED')+(d.protection_error?' · '+d.protection_error:'');
  document.getElementById('executionMode').textContent=d.strategy_execution_mode||'MONITOR ONLY';
  const signalBox=document.getElementById('strategySignals'); signalBox.innerHTML=''; signalBox.className='signal-list';
  if(d.strategy_signals&&d.strategy_signals.length){d.strategy_signals.forEach(s=>{const row=document.createElement('div');row.className='signal-row';const left=document.createElement('div');const name=document.createElement('strong');name.textContent=s.instrument||'—';const meta=document.createElement('div');meta.className='signal-meta';meta.textContent=(s.signal||'WAIT')+(s.rsi!==undefined&&s.rsi!==null?' · RSI '+Number(s.rsi).toFixed(2):'')+(s.buy_zone?' · '+s.buy_zone:'');left.append(name,meta);const right=document.createElement('div');right.textContent=s.error?'BLOCKED':(s.action||'MONITOR');row.append(left,right);signalBox.appendChild(row)});document.getElementById('executionUpdated').textContent='Posledná kontrola: '+(d.strategy_execution_last_update_ms?new Date(d.strategy_execution_last_update_ms).toLocaleTimeString('sk-SK'):'—')+(d.strategy_execution_error?' · '+d.strategy_execution_error:'');}
  else {signalBox.className='signal-list hint';signalBox.textContent=d.strategy_execution_error||'Čakám na aktuálne údaje scanneru a OKX účtu.';document.getElementById('executionUpdated').textContent='Vyhodnotenie zatiaľ neprebehlo.';}
  msg.textContent=d.message;
  document.getElementById('updated').textContent='Aktualizované: '+new Date().toLocaleTimeString('sk-SK');
 }catch(e){msg.textContent='Nepodarilo sa načítať stav dashboardu.';}
}
async function loadApexSettings(){
 const status=document.getElementById('strategySaved');
 try{
  const r=await fetch('/api/strategies/apex_612_rsi/settings',{cache:'no-store'});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const d=await r.json(); const s=d.settings;
  Object.keys(s).forEach(k=>{const el=document.getElementById(k);if(!el)return;if(el.type==='checkbox')el.checked=!!s[k];else el.value=s[k];});
  status.textContent=d.saved?'ULOŽENÉ V SQLITE':'PREDVOLENÉ HODNOTY';
 }catch(e){status.textContent='NEDOSTUPNÉ';document.getElementById('settingsMessage').textContent='Nastavenia sa nepodarilo načítať.';}
}
async function saveApexSettings(){
 const ids=['rsi_enabled','rsi_len','rsi_buy1_enabled','rsi_buy1_level','rsi_buy2_enabled','rsi_buy2_level','rsi_buy3_enabled','rsi_buy3_level','rsi_sell_level','rsi_only_confirmed','rsi_sell_exit_enabled','candle_type','rsi_smooth_enabled','rsi_smooth_type','rsi_smooth_len','require_fresh_buy_after_exit','reentry_cooldown_sec','rsi_15m_filter_enabled','fib_filter_enabled','fib_pivot_len','fib_selected_level','hma_enabled','hma_period'];
 const payload={};
 ids.forEach(k=>{const el=document.getElementById(k);payload[k]=el.type==='checkbox'?el.checked:(el.type==='number'?Number(el.value):el.value);});
 const msg=document.getElementById('settingsMessage'); const btn=document.getElementById('saveApexSettings');
 btn.disabled=true;msg.textContent='Ukladám nastavenia…';
 try{
  const r=await fetch('/api/strategies/apex_612_rsi/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();
  if(!r.ok) throw new Error(d.detail||'Uloženie zlyhalo.');
  msg.textContent='Nastavenia boli uložené do SQLite a stratégia ich používa.';
  document.getElementById('strategySaved').textContent='ULOŽENÉ V SQLITE';
 }catch(e){msg.textContent=e.message||'Nastavenia sa nepodarilo uložiť.';}
 finally{btn.disabled=false;}
}
refreshStatus();
loadApexSettings();
loadExitSettings();
loadRiskSettings();
setInterval(refreshStatus,30000);
</script></body></html>"""


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
