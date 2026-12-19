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
from botko_engine.accounting.fifo import calculate_fifo_realized_pnl
from botko_engine.orders.service import OrderService, OrderOutcomeUnknown
from botko_engine.strategy import Apex612Strategy, Apex612Settings
from botko_engine.strategy.volume_fib import VolumeFibStrategy
from botko_engine.strategy.trend import HmaStrategy, PsarStrategy, T3Strategy, TrendPullbackStrategy
from botko_engine.strategy.swing_fib import SwingFibStrategy
from botko_engine.strategy.candles45 import read_candles
from botko_engine.positions import PositionManager
from botko_engine.positions.exit_manager import ExitManager
from botko_engine.trading.autotrader import (
    AutoTrader, AutoTraderConfig, ENABLE_CONFIRMATION as AUTOTRADER_CONFIRMATION, okx_bar, STRATEGY_LABELS,
)
from botko_engine.trading.strategy_profile import (
    RECOMMENDED, StrategyProfile, clear_profile, load_history, load_profile, save_profile,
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


def apply_saved_strategy_profile() -> None:
    """Load the owner's saved strategy profile at startup (env + APEX defaults otherwise)."""
    if _store is None:
        return
    try:
        profile, saved = load_profile(_store)
        if not saved:
            return
        if _autotrader is not None:
            _autotrader.apply_profile(profile)
        elif _strategy is not None:
            _strategy.settings = profile.apex_settings(_strategy.settings)
    except Exception as exc:
        _runtime_status["autotrader_error"] = f"Uložené nastavenia stratégie: {type(exc).__name__}: {exc}"


from botko_engine.notify.telegram import TelegramNotifier

_notifier = TelegramNotifier.from_env()


def _okx_candles(inst: str, bar: str, limit: int) -> dict:
    """OKX candles for every bot timeframe; 45m is built from 15m candles."""
    return read_candles(lambda i, b, n: _client.get_candles(i, okx_bar(b), n), inst, bar, limit)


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
            volume_fib=VolumeFibStrategy(
                _okx_candles, state_store=_store,
            ),
            extra_strategies={
                "PSAR": PsarStrategy(_okx_candles,
                                     state_store=_store),
                "HMA": HmaStrategy(_okx_candles,
                                   state_store=_store),
                "TREND_PULLBACK": TrendPullbackStrategy(
                    _okx_candles, state_store=_store),
                "T3": T3Strategy(_okx_candles, state_store=_store),
                "SWING_FIB": SwingFibStrategy(_okx_candles, state_store=_store),
            },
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
            strategy_settings = Apex612Settings(entry_mode=os.getenv("BOTKO_AUTO_ENTRY_MODE", "A").strip().upper() or "A",
                                                hma_filter_enabled=True)
            strategy_settings.validate()
        except ValueError as exc:
            _runtime_status["autotrader_error"] = str(exc)
            strategy_settings = Apex612Settings(hma_filter_enabled=True)
        # OKX bar names are case-sensitive (1H, not 1h); the strategy lower-cases timeframes.
        _strategy = Apex612Strategy(
            _okx_candles,
            strategy_settings, state_store=_store,
        )
    _autotrader = build_autotrader()
    if _autotrader is not None and _notifier.configured:
        _autotrader.notifier = _notifier.notify
        _notifier.notify("🤖 Botko server spustený (DEMO)\nAuto obchodovanie: "
                         + ("ZAPNUTÉ" if _autotrader.switch_on() else "VYPNUTÉ")
                         + ". Budem posielať nákupy, predaje a zastavenia.")
    apply_saved_strategy_profile()
    task = asyncio.create_task(engine_monitor_loop())
    accounting_task = asyncio.create_task(accounting_reconciliation_loop())
    order_recovery_task = asyncio.create_task(order_recovery_loop())
    autotrader_task = asyncio.create_task(autotrader_loop())
    scanner_task = asyncio.create_task(scanner_loop())
    summary_task = asyncio.create_task(daily_summary_loop())
    try:
        yield
    finally:
        task.cancel()
        accounting_task.cancel()
        order_recovery_task.cancel()
        autotrader_task.cancel()
        scanner_task.cancel()
        summary_task.cancel()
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
            "max_daily_loss_pct": os.getenv("BOTKO_MAX_DAILY_LOSS_PCT", "3"),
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
    max_daily_loss_pct: str = Field(default="3", min_length=1, max_length=10)


class StrategyEvalRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    timeframe: str = Field(default="15m", pattern="^(3m|5m|8m|10m|15m|30m|1H|2H|4H|1h|2h|4h)$")


class ManualBuyRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    usdc: str = Field(min_length=1, max_length=20)
    confirmation: str = Field(min_length=8, max_length=80)


class ManualSellRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    owner: str = Field(default="AUTO", pattern="^(AUTO|MANUAL)$")
    confirmation: str = Field(min_length=8, max_length=80)


MANUAL_CONFIRMATION = "BOTKO_DEMO_MANUAL"


class OrderRequest(BaseModel):
    instrument: str = Field(min_length=5, max_length=32)
    side: str = Field(pattern="^(BUY|SELL|buy|sell)$")
    size: str = Field(min_length=1, max_length=40)
    price: str = Field(min_length=1, max_length=40)
    confirmation: str = Field(min_length=8, max_length=80)


class StrategyProfileRequest(BaseModel):
    profile: dict[str, Any] = Field(default_factory=dict)
    reset_to_defaults: bool = False


class AutoTraderSwitchRequest(BaseModel):
    confirmation: str = Field(default="", max_length=80)


class AutoTraderPauseRequest(BaseModel):
    paused: bool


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


def _scanner_pairs() -> list[str]:
    pairs = list(_runtime_status.get("pairs") or [])
    if _autotrader is not None:
        pairs += list(_autotrader.config.instruments)
    return sorted(dict.fromkeys(pairs))


DAILY_SUMMARY_HOUR = int(os.getenv("BOTKO_DAILY_SUMMARY_HOUR", "21") or "21")


def send_daily_summary_if_due(now_s: float | None = None) -> bool:
    """Send today's Telegram summary once, after DAILY_SUMMARY_HOUR local time."""
    from datetime import datetime
    from botko_engine.trading.daily import TZ, daily_loss_limit, day_stats, local_day, summary_text
    if _store is None or not _notifier.configured:
        return False
    now_s = time.time() if now_s is None else now_s
    day = local_day(now_s)
    if datetime.fromtimestamp(now_s, TZ).hour < DAILY_SUMMARY_HOUR:
        return False
    settings = _store.get_engine_settings()
    if settings.get("daily_summary_sent_day") == day:
        return False
    stats = day_stats(_store.list_botko_fills(), now_s)
    limit = daily_loss_limit(settings)
    try:
        positions = [p for p in _position_manager.list_open_positions()
                     if not (_autotrader and _autotrader.is_dust_cached(p.instrument, p.quantity))] \
            if _position_manager is not None else []
    except Exception:
        positions = []
    text = summary_text(
        stats, open_positions=len(positions), auto_on=bool(_autotrader and _autotrader.switch_on()),
        strategy=STRATEGY_LABELS.get(str(_autotrader.config.strategy), "") if _autotrader else "—",
        limit_usdc=limit, blocked=limit > 0 and stats["realized_usdc"] <= -limit)
    _store.save_engine_settings({"daily_summary_sent_day": day}, int(now_s * 1000))
    return _notifier.notify(text)


async def daily_summary_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(send_daily_summary_if_due)
        except Exception as exc:
            print(f"[TELEGRAM] daily summary failed: {type(exc).__name__}")
        await asyncio.sleep(60)


async def scanner_loop() -> None:
    """Refresh the read-only market scanner (all allowed pairs, LIVE data) every 60 s."""
    await asyncio.sleep(15)
    while True:
        try:
            pairs = _scanner_pairs()
            if _autotrader is not None and pairs:
                await asyncio.to_thread(_autotrader.scan_market, pairs)
                _runtime_status["scanner_error"] = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_status["scanner_error"] = f"{type(exc).__name__}: {exc}"
        await asyncio.sleep(60)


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
        "max_daily_loss_pct": os.getenv("BOTKO_MAX_DAILY_LOSS_PCT", "3"),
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


def _ticker_last(instrument: str) -> Decimal | None:
    if _client is None:
        return None
    try:
        rows = _client.get_ticker(instrument).get("data") or []
        if len(rows) == 1 and str(rows[0].get("instId") or "").upper() == instrument:
            value = Decimal(str(rows[0].get("last")))
            return value if value.is_finite() and value > 0 else None
    except Exception:
        return None
    return None


def _fifo_key(row: dict) -> str:
    return f"{str(row.get('instrument') or '').upper()}:{row.get('trade_id')}"


def _position_rounds(fills_oldest_first: list[dict]) -> dict[str, str]:
    """Map each fill's FIFO key to one trade ("round"): from the first BUY until the pair is flat again.

    Partial sells (take-profit pieces, several SELL orders) and extra buys of one position
    therefore count as ONE trade in the win rate. A pair is "flat" when what is left is
    under 2 % of the most it held in that round (fee rounding dust).
    """
    held: dict[str, Decimal] = {}
    peak: dict[str, Decimal] = {}
    round_no: dict[str, int] = {}
    out: dict[str, str] = {}
    for row in fills_oldest_first:
        inst = str(row.get("instrument") or "").upper()
        side = str(row.get("side") or "").lower()
        try:
            qty = abs(Decimal(str(row.get("net_base_qty") or row.get("quantity") or "0")))
        except Exception:
            qty = Decimal("0")
        cur = held.get(inst, Decimal("0"))
        if side == "buy":
            if cur <= peak.get(inst, Decimal("0")) * Decimal("0.02"):
                round_no[inst] = round_no.get(inst, 0) + 1
                peak[inst] = Decimal("0")
            cur += qty
            peak[inst] = max(peak.get(inst, Decimal("0")), cur)
        elif side == "sell":
            cur = max(Decimal("0"), cur - qty)
        held[inst] = cur
        out[_fifo_key(row)] = f"{inst}:{round_no.get(inst, 0)}"
    return out


def build_live_dashboard() -> dict[str, Any]:
    """Read-only trading view: positions with mark price, recent Botko trades, realized P&L."""
    now_ms = int(time.time() * 1000)
    result: dict[str, Any] = {"mode": "DEMO", "generated_at_ms": now_ms, "positions": [],
                              "recent_trades": [], "pnl": {}, "errors": []}
    if _store is None:
        result["errors"].append("Persistentné úložisko nie je pripravené.")
        return result
    zero = Decimal("0")
    total_value = total_cost = zero
    for owner, prefix in (("AUTO", "BKS"), ("MANUAL", "BKO")):
        try:
            positions = PositionManager(_store, prefixes=(prefix,)).list_open_positions()
        except Exception as exc:
            result["errors"].append(f"{owner} pozície: {type(exc).__name__}: {exc}")
            continue
        for position in positions:
            if _autotrader is not None and _autotrader.is_dust_cached(position.instrument, position.quantity):
                continue  # fee-rounding remainder below the OKX minimum: not a sellable position
            item = {**position.as_dict(), "owner": owner, "last_price": None,
                    "market_value_usdc": None, "unrealized_pnl_usdc": None, "unrealized_pnl_pct": None}
            last = _ticker_last(position.instrument)
            if last is not None:
                value = position.quantity * last
                pnl = value - position.remaining_cost_usdc
                item.update({
                    "last_price": format(last, "f"), "market_value_usdc": format(value.quantize(Decimal("0.01")), "f"),
                    "unrealized_pnl_usdc": format(pnl.quantize(Decimal("0.01")), "f"),
                    "unrealized_pnl_pct": format((pnl / position.remaining_cost_usdc * 100).quantize(Decimal("0.01")), "f")
                    if position.remaining_cost_usdc > 0 else None,
                })
                total_value += value
                total_cost += position.remaining_cost_usdc
            result["positions"].append(item)
    try:
        realized: dict[str, dict] = calculate_fifo_realized_pnl(_store.list_botko_fills())
    except Exception as exc:
        realized = {}
        result["errors"].append(f"FIFO P&L: {type(exc).__name__}: {exc}")
    day_start_ms = now_ms - now_ms % 86_400_000
    realized_total = realized_today = zero
    closed = wins = 0
    fills_by_key: dict[str, dict] = {}
    all_fills: list[dict] = []
    try:
        recent = _store.list_botko_fills(limit=30)
        all_fills = _store.list_botko_fills()
        # FIFO results are keyed "INSTRUMENT:trade_id" (trade ids are unique per instrument only).
        fills_by_key = {_fifo_key(row): row for row in all_fills}
    except Exception as exc:
        recent = []
        result["errors"].append(f"Obchody: {type(exc).__name__}: {exc}")
    # One position is often sold in several pieces (split fills, partial take-profits):
    # the win rate counts whole trades (buy → flat again), not pieces.
    try:
        rounds = _position_rounds(all_fills)
    except Exception:
        rounds = {}
    sell_orders: dict[str, Decimal] = {}
    for key, item in realized.items():
        value = str(item.get("realized_pnl_usdc") or "")
        if not value:
            continue
        pnl = Decimal(value)
        realized_total += pnl
        row = fills_by_key.get(key) or {}
        if int(row.get("timestamp_ms") or 0) >= day_start_ms:
            realized_today += pnl
        order_key = rounds.get(key) or f"{key.split(':', 1)[0]}:{row.get('order_id') or key}"
        sell_orders[order_key] = sell_orders.get(order_key, zero) + pnl
    closed = len(sell_orders)
    wins = sum(1 for pnl in sell_orders.values() if pnl > 0)
    unrealized = total_value - total_cost
    result["pnl"] = {
        "realized_total_usdc": format(realized_total.quantize(Decimal("0.01")), "f"),
        "realized_today_usdc": format(realized_today.quantize(Decimal("0.01")), "f"),
        "unrealized_usdc": format(unrealized.quantize(Decimal("0.01")), "f"),
        "open_value_usdc": format(total_value.quantize(Decimal("0.01")), "f"),
        "closed_sells": closed, "winning_sells": wins, "closed_trades": closed, "winning_trades": wins,
        "win_rate_pct": format((Decimal(wins) / closed * 100).quantize(Decimal("0.1")), "f") if closed else None,
    }
    for row in recent:
        quantity = Decimal(str(row.get("quantity") or "0"))
        price = Decimal(str(row.get("price") or "0"))
        trade = realized.get(_fifo_key(row), {})
        result["recent_trades"].append({
            "timestamp_ms": int(row.get("timestamp_ms") or 0), "instrument": row.get("instrument"),
            "side": str(row.get("side") or "").upper(),
            "owner": "AUTO" if str(row.get("client_order_id") or "").upper().startswith("BKS") else "MANUAL",
            "quantity": format(quantity, "f"), "price": format(price, "f"),
            "value_usdc": format((quantity * price).quantize(Decimal("0.01")), "f"),
            "fee": row.get("fee"), "fee_currency": row.get("fee_currency"),
            "realized_pnl_usdc": trade.get("realized_pnl_usdc") or None,
        })
    return result


@app.get("/api/dashboard/live")
async def live_dashboard(_: str = Depends(require_dashboard_auth)):
    try:
        payload = await asyncio.to_thread(build_live_dashboard)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Živé údaje nie sú dostupné ({type(exc).__name__}).") from exc
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/autotrader")
def autotrader_status(_: str = Depends(require_dashboard_auth)):
    if _autotrader is None:
        return JSONResponse({"available": False, "active": False, "mode": "DEMO",
                             "error": _runtime_status.get("autotrader_error")
                             or "Auto-trader nie je inicializovaný (chýba OKX klient, úložisko alebo stratégia)."},
                            headers={"Cache-Control": "no-store"})
    try:
        payload = {"available": True, **_autotrader.status(), "error": _runtime_status.get("autotrader_error"),
                   "telegram": _notifier.status(),
                   "build": (os.getenv("RENDER_GIT_COMMIT") or "")[:7]}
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


class CompoundRequest(BaseModel):
    enabled: bool
    start_usdc: str = Field(min_length=1, max_length=40)
    parallel: int
    reset: bool = False


@app.get("/api/compound")
def compound_get(_: str = Depends(require_dashboard_auth)):
    """Compound interest (zložené úročenie): pool, amount per trade, warnings."""
    if _autotrader is None:
        raise HTTPException(status_code=503, detail="Auto-trader nie je inicializovaný.")
    return JSONResponse(_autotrader.compound_status(fresh=True), headers={"Cache-Control": "no-store"})


@app.post("/api/compound")
def compound_save(payload: CompoundRequest, _: str = Depends(require_dashboard_auth)):
    """Turn compound interest on/off or change its amount / number of trades. Never changes risk limits."""
    from botko_engine.trading import compound
    if _autotrader is None or _store is None:
        raise HTTPException(status_code=503, detail="Auto-trader nie je inicializovaný.")
    try:
        compound.save(_store, enabled=payload.enabled, start_usdc=payload.start_usdc, parallel=payload.parallel,
                      now_ms=int(time.time() * 1000), reset=payload.reset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(_autotrader.compound_status(fresh=True), headers={"Cache-Control": "no-store"})


@app.post("/api/autotrader/pause")
def autotrader_pause(payload: AutoTraderPauseRequest, _: str = Depends(require_dashboard_auth)):
    """Pause only new automatic BUYs; exits and manual trades keep working."""
    if _autotrader is None:
        raise HTTPException(status_code=503, detail="Auto-trader nie je inicializovaný.")
    _autotrader.set_paused(bool(payload.paused))
    return JSONResponse({"status": "paused" if payload.paused else "running", **_autotrader.status()},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/autotrader/disable")
def autotrader_disable(payload: AutoTraderSwitchRequest, _: str = Depends(require_dashboard_auth)):
    """Kill switch: always allowed. Orders already in flight are still reconciled."""
    if _autotrader is None:
        if _store is not None:
            _store.save_engine_settings({"auto_trading_enabled": "0"}, int(time.time() * 1000))
        return JSONResponse({"status": "disabled", "available": False}, headers={"Cache-Control": "no-store"})
    _autotrader.disable("Vypnuté z dashboardu.")
    return JSONResponse({"status": "disabled", **_autotrader.status()}, headers={"Cache-Control": "no-store"})


def _strategy_profile_payload() -> dict[str, Any]:
    profile, saved = load_profile(_store)
    defaults = StrategyProfile.defaults()
    return {
        "mode": "DEMO", "saved": saved, "profile": profile.as_dict(), "defaults": defaults.as_dict(),
        "recommended": RECOMMENDED,
        "differs_from_defaults": sorted(profile.changes_from(defaults)),
        "allowed_pairs": list(_runtime_status.get("pairs") or []),
        "locked_while_open": ["timeframe", "entry_mode"],
        "has_open_strategy_exposure": bool(_autotrader and _autotrader.has_open_strategy_exposure(offline=True)),
        "order_in_flight": bool(_autotrader and _autotrader.has_order_in_flight()),
        "history": load_history(_store)[:10],
        "applied": _autotrader is not None,
    }


def _scanner_payload() -> dict[str, Any]:
    scan = dict(_autotrader.last_scan) if _autotrader is not None else {"rows": [], "updated_at_ms": None}
    return {**scan, "mode": "DEMO", "market_data": "LIVE", "execution": "DEMO",
            "available": _autotrader is not None, "error": _runtime_status.get("scanner_error")}


_backtest_service = None
BACKTEST_FEE_PCT = 0.1   # OKX SPOT taker fee (regular tier), charged on BUY and SELL


BACKTEST_TIMEFRAMES = ("5m", "15m", "30m", "45m", "1H", "2H", "4H")


class BacktestRequest(BaseModel):
    days: int = 7
    timeframe: str = ""   # empty = the bot's current timeframe


def _backtest_factories() -> dict:
    """Fresh copies of the bot's strategies with the owner's current settings."""
    import copy
    factories = {}
    for key, strategy in _autotrader.strategies.items():
        settings = copy.deepcopy(strategy.settings)
        factories[key] = (lambda cls, st: (lambda: cls(lambda *a: {}, copy.deepcopy(st))))(type(strategy), settings)
    return factories


@app.post("/api/telegram/test")
def telegram_test(_: str = Depends(require_dashboard_auth)):
    """Send one test message now (the token never leaves the server)."""
    try:
        _notifier.send_now("✅ Botko: testovacia správa. Upozornenia fungujú (DEMO).")
    except RuntimeError as exc:
        raise HTTPException(status_code=502 if _notifier.configured else 400, detail=str(exc)) from exc
    return {"ok": True, **_notifier.status()}


@app.get("/api/backtest")
def backtest_status(_: str = Depends(require_dashboard_auth)):
    state = _backtest_service.snapshot() if _backtest_service is not None else {"status": "idle"}
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@app.post("/api/backtest/run")
def backtest_run(request: BacktestRequest, _: str = Depends(require_dashboard_auth)):
    """Replay every strategy on past LIVE candles of all scanner pairs. Read-only, never orders."""
    global _backtest_service
    if _autotrader is None or _client is None:
        raise HTTPException(status_code=503, detail="Bot nie je pripravený (chýba OKX klient alebo úložisko).")
    if _optimizer_service is not None and _optimizer_service.busy():
        raise HTTPException(status_code=409, detail="Práve beží hľadanie najlepšieho nastavenia. Počkaj alebo ho zruš.")
    from botko_engine.backtest.service import BacktestService
    if _backtest_service is None:
        _backtest_service = BacktestService(_client)
    timeframe = okx_bar(request.timeframe) if request.timeframe.strip() else okx_bar(_autotrader.config.timeframe)
    if request.timeframe.strip() and timeframe not in BACKTEST_TIMEFRAMES:
        raise HTTPException(status_code=400, detail="Timeframe testu musí byť " + ", ".join(BACKTEST_TIMEFRAMES) + ".")
    try:
        state = _backtest_service.start(
            pairs=_scanner_pairs(), timeframe=timeframe, bar=timeframe,
            days=int(request.days), factories=_backtest_factories(),
            exit_settings=_autotrader.exits.settings, fee_pct=BACKTEST_FEE_PCT,
            market_filter=_autotrader.market_filter.settings, chop_filter=_autotrader.chop_filter,
            profile=load_profile(_store)[0].as_dict())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


_optimizer_service = None


class OptimizerRequest(BaseModel):
    days: int = 14
    timeframe: str = "30m"


def _optimizer_message(state: dict) -> str:
    from botko_engine.trading.autotrader import STRATEGY_LABELS
    rows = (state.get("result") or {}).get("candidates") or []
    head = f"🔎 Hľadanie najlepšieho nastavenia hotové (DEMO)\n{state.get('days')} dní · {state.get('timeframe')}"
    verified = [r for r in rows if r.get("verified")]
    if not verified:
        return head + "\nŽiadne nastavenie nebolo v zisku v oboch častiach testu. Odporúčam nechať bota na PAUZE."
    lines = [head, "Najlepšie overené:"]
    for r in verified[:3]:
        lines.append(f"• {STRATEGY_LABELS.get(r['strategy'], r['strategy'])} – {r['label']}: "
                     f"{r['total_pct']:+.2f} % · {r['trades']} obch. · úspešnosť {r['win_rate_pct']} %")
    return "\n".join(lines) + "\nPodrobnosti a tlačidlo POUŽIŤ sú na dashboarde."


@app.get("/api/optimizer")
def optimizer_status(_: str = Depends(require_dashboard_auth)):
    state = _optimizer_service.snapshot() if _optimizer_service is not None else {"status": "idle"}
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@app.post("/api/optimizer/run")
def optimizer_run(request: OptimizerRequest, _: str = Depends(require_dashboard_auth)):
    """Try ~24 settings of all strategies on past LIVE candles. Read-only, never orders."""
    global _optimizer_service
    if _autotrader is None or _client is None:
        raise HTTPException(status_code=503, detail="Bot nie je pripravený (chýba OKX klient alebo úložisko).")
    timeframe = okx_bar(request.timeframe or "30m")
    if timeframe not in BACKTEST_TIMEFRAMES:
        raise HTTPException(status_code=400, detail="Timeframe musí byť " + ", ".join(BACKTEST_TIMEFRAMES) + ".")
    if _backtest_service is not None and _backtest_service.busy():
        raise HTTPException(status_code=409, detail="Práve beží vyhodnotenie stratégií. Počkaj alebo ho zruš.")
    from botko_engine.backtest.service import OptimizerService
    if _optimizer_service is None:
        _optimizer_service = OptimizerService(_client)
    on_done = (lambda st: _notifier.notify(_optimizer_message(st))) if _notifier.configured else None
    try:
        state = _optimizer_service.start(pairs=_scanner_pairs(), timeframe=timeframe, bar=timeframe,
                                         days=int(request.days), fee_pct=BACKTEST_FEE_PCT, on_done=on_done)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


class JobControlRequest(BaseModel):
    action: str   # pause | resume | cancel


def _control(service, request: JobControlRequest):
    if service is None:
        raise HTTPException(status_code=409, detail="Nič nebeží.")
    try:
        state = service.control(request.action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@app.post("/api/backtest/control")
def backtest_control(request: JobControlRequest, _: str = Depends(require_dashboard_auth)):
    """Pause, resume or cancel the running backtest."""
    return _control(_backtest_service, request)


@app.post("/api/optimizer/control")
def optimizer_control(request: JobControlRequest, _: str = Depends(require_dashboard_auth)):
    """Pause, resume or cancel the running optimizer."""
    return _control(_optimizer_service, request)


class SimulateRequest(BaseModel):
    key: str                      # strategy key (backtest) or candidate id (optimizer)
    balance: float = 5000
    order_usdc: float = 500
    max_parallel: int = 4
    daily_loss_pct: float = 3
    max_exposure_usdc: float = 0
    pairs: list[str] | None = None
    compound: bool = False


def _simulate(service, request: SimulateRequest):
    if service is None:
        raise HTTPException(status_code=409, detail="Najprv spusti test a počkaj, kým skončí.")
    if not (0 < request.balance <= 10_000_000 and 0 < request.order_usdc <= request.balance
            and 1 <= request.max_parallel <= 20 and 0 <= request.daily_loss_pct <= 100
            and request.max_exposure_usdc >= 0):
        raise HTTPException(status_code=400, detail="Skontroluj čísla: zostatok > 0, suma na obchod najviac zostatok, "
                                                    "paralelné 1–20, denný limit 0–100 %.")
    try:
        result = service.simulate(request.key, balance=request.balance, order_usdc=request.order_usdc,
                                  max_parallel=request.max_parallel, daily_loss_pct=request.daily_loss_pct,
                                  max_exposure_usdc=request.max_exposure_usdc, pairs=request.pairs,
                                  compound=request.compound)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/api/backtest/simulate")
def backtest_simulate(request: SimulateRequest, _: str = Depends(require_dashboard_auth)):
    """Account simulation (balance, amount per trade, parallel trades, daily limit). Read-only maths."""
    return _simulate(_backtest_service, request)


@app.post("/api/optimizer/simulate")
def optimizer_simulate(request: SimulateRequest, _: str = Depends(require_dashboard_auth)):
    """Account simulation of one optimizer candidate. Read-only maths."""
    return _simulate(_optimizer_service, request)


_top_movers_cache: dict[str, tuple[float, dict]] = {}


@app.get("/api/market/top-movers")
def market_top_movers(quote: str = "USDC", _: str = Depends(require_dashboard_auth)):
    """OKX LIVE SPOT top gainers/losers over 24 h. Read-only, cached 60 s."""
    from botko_engine.market.top_movers import QUOTES, top_movers
    quote = str(quote or "USDC").upper()
    if quote not in QUOTES:
        raise HTTPException(status_code=400, detail="Mena musí byť USDC alebo USDT.")
    if _client is None:
        raise HTTPException(status_code=503, detail="OKX klient nie je pripravený.")
    cached = _top_movers_cache.get(quote)
    now = time.time()
    if cached and now - cached[0] < 60:
        return JSONResponse(cached[1], headers={"Cache-Control": "no-store"})
    try:
        rows = _client.get_spot_tickers(demo=False).get("data") or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX trh nie je dostupný ({type(exc).__name__}).") from exc
    payload = {"quote": quote, "updated_at_ms": int(now * 1000), "source": "OKX LIVE SPOT · 24 h",
               **top_movers(rows, quote=quote, bot_pairs=_runtime_status.get("pairs") or [])}
    _top_movers_cache[quote] = (now, payload)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/scanner")
def get_scanner(_: str = Depends(require_dashboard_auth)):
    return JSONResponse(_scanner_payload(), headers={"Cache-Control": "no-store"})


@app.post("/api/scanner/refresh")
async def refresh_scanner(_: str = Depends(require_dashboard_auth)):
    """Scan now (read-only, never orders). Throttled to one scan per 15 s."""
    if _autotrader is None:
        raise HTTPException(status_code=503, detail="Skener nie je pripravený (chýba OKX klient alebo úložisko).")
    last = _autotrader.last_scan.get("updated_at_ms") or 0
    pairs = _scanner_pairs()
    if not pairs:
        raise HTTPException(status_code=503, detail="Zoznam párov sa ešte nenačítal z OKX.")
    if time.time() * 1000 - last >= 15_000:
        try:
            await asyncio.to_thread(_autotrader.scan_market, pairs)
            _runtime_status["scanner_error"] = None
        except Exception as exc:
            _runtime_status["scanner_error"] = f"{type(exc).__name__}: {exc}"
    return JSONResponse(_scanner_payload(), headers={"Cache-Control": "no-store"})


@app.get("/api/strategy/profile")
def get_strategy_profile(_: str = Depends(require_dashboard_auth)):
    if _store is None:
        raise HTTPException(status_code=503, detail="Persistentné úložisko nie je pripravené.")
    try:
        payload = _strategy_profile_payload()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Nastavenia stratégie nie sú dostupné ({type(exc).__name__}).") from exc
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.put("/api/strategy/profile")
def update_strategy_profile(payload: StrategyProfileRequest, _: str = Depends(require_dashboard_auth)):
    """Validate, apply to the running bot (between cycles) and only then persist."""
    if _store is None:
        raise HTTPException(status_code=503, detail="Persistentné úložisko nie je pripravené.")
    previous, _saved = load_profile(_store)
    try:
        if payload.reset_to_defaults:
            profile = StrategyProfile.defaults()
        else:
            profile = StrategyProfile.from_dict(payload.profile, base=previous)
        if not profile.instruments:
            raise ValueError("Vyber aspoň jeden pár, ktorý má bot obchodovať.")
        allowed = set(_runtime_status.get("pairs") or [])
        if allowed:
            missing = [pair for pair in profile.instruments if pair not in allowed]
            if missing:
                raise ValueError(f"Tieto páry nie sú povolené pre DEMO účet: {', '.join(missing)}.")
        if _autotrader is not None:
            _autotrader.apply_profile(profile)
        elif _strategy is not None:
            _strategy.settings = profile.apex_settings(_strategy.settings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    now_ms = int(time.time() * 1000)
    if payload.reset_to_defaults:
        changes = save_profile(_store, profile, previous, now_ms, note="Obnovené štandardné nastavenia")
        clear_profile(_store, now_ms)
    else:
        changes = save_profile(_store, profile, previous, now_ms)
    print(f"[STRATEGY] profile updated: {sorted(changes)}", flush=True)
    return JSONResponse({"status": "saved", "changed": sorted(changes), **_strategy_profile_payload()},
                        headers={"Cache-Control": "no-store"})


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
    try:
        daily_loss = Decimal(str(payload.max_daily_loss_pct).replace(",", "."))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Denný limit straty musí byť číslo.") from exc
    if not daily_loss.is_finite() or not Decimal("0") <= daily_loss <= Decimal("50"):
        raise HTTPException(status_code=400, detail="Denný limit straty musí byť 0 až 50 % (0 = vypnutý).")
    settings = {key: format(value, "f") for key, value in values.items()}
    settings["max_open_positions"] = str(payload.max_open_positions)
    settings["max_daily_loss_pct"] = format(daily_loss.normalize(), "f")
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


def _manual_order(action) -> JSONResponse:
    if _autotrader is None:
        raise HTTPException(status_code=503, detail="Bot nie je pripravený (OKX DEMO nepripojené).")
    try:
        result = action()
    except PermissionError as exc:
        raise HTTPException(status_code=423, detail=str(exc)) from exc
    except (ValueError, ConfigurationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OrderOutcomeUnknown as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OKX DEMO objednávku sa nepodarilo bezpečne odoslať ({type(exc).__name__}).") from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/api/manual/buy")
def manual_buy(payload: ManualBuyRequest, _: str = Depends(require_dashboard_auth)):
    """Owner's manual DEMO BUY; the bot then protects it like its own position."""
    if payload.confirmation != MANUAL_CONFIRMATION:
        raise HTTPException(status_code=400, detail="Chýba potvrdenie ručného DEMO obchodu.")
    return _manual_order(lambda: _autotrader.manual_buy(payload.instrument, payload.usdc))


@app.post("/api/manual/sell")
def manual_sell(payload: ManualSellRequest, _: str = Depends(require_dashboard_auth)):
    """Owner's manual DEMO SELL of a whole position (bot or manual), any time."""
    if payload.confirmation != MANUAL_CONFIRMATION:
        raise HTTPException(status_code=400, detail="Chýba potvrdenie ručného DEMO obchodu.")
    return _manual_order(lambda: _autotrader.manual_sell(payload.instrument, payload.owner))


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


# Dashboard markup lives in its own file so it can be edited and reviewed as HTML.
PAGE = (ROOT / "botko_engine" / "api" / "dashboard.html").read_text(encoding="utf-8")


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
