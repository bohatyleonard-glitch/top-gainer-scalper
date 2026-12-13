import asyncio
import base64
import csv
import gzip
import io
import re
import zipfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import hashlib
import hmac
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from jinja2 import Environment
import uvicorn

# --- OKX KLUCE & BEZPECNOST (NACITAVAJU SA Z ENV PREMENNYCH) ---
OKX_API_KEY = os.getenv("OKX_API_KEY", "").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "").strip()

# --- TELEGRAM NOTIFIKACIE & INTERAKTIVNY BOT ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

# Súkromné požiadavky idú na účet určený OKX_SIMULATED.
# Predvolené je DEMO; LIVE vyžaduje explicitné OKX_SIMULATED=0.
OKX_SIMULATED = os.getenv("OKX_SIMULATED", "1").strip()
if OKX_SIMULATED not in {"0", "1"}:
    raise RuntimeError("Neplatné OKX_SIMULATED: povoľené sú výhradne hodnoty 1 (DEMO) alebo 0 (LIVE).")
if OKX_SIMULATED == "0" and os.getenv("APEX_LIVE_CONFIRM", "").strip() != "I_UNDERSTAND_REAL_FUNDS":
    raise RuntimeError("LIVE režim zablokovaný: nastav APEX_LIVE_CONFIRM=I_UNDERSTAND_REAL_FUNDS až po vedomom schválení ostrého obchodovania.")
OKX_ACCOUNT_MODE = "DEMO" if OKX_SIMULATED == "1" else "LIVE"
if OKX_ACCOUNT_MODE == "DEMO":
    _env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
    OKX_PRIVATE_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or "www.okx.com" in _env_demo_url) else _env_demo_url
else:
    OKX_PRIVATE_BASE_URL = (
        os.getenv("OKX_LIVE_BASE_URL", "https://www.okx.com").strip().rstrip("/")
        or "https://www.okx.com"
    )
# Verejné trhové dáta zostávajú na OKX Live.
OKX_PUBLIC_URL = os.getenv("OKX_PUBLIC_URL", "https://www.okx.com").strip().rstrip("/")
BLOCKPIT_INTEGRATION_NAME = os.getenv("BLOCKPIT_INTEGRATION_NAME", "OKX").strip() or "OKX"


def _resolve_state_file_path() -> str:
    custom_path = os.getenv("BOT_STATE_FILE", "").strip()
    if custom_path:
        return custom_path
    try:
        os.makedirs("/var/data", exist_ok=True)
        test_p = "/var/data/.write_test"
        with open(test_p, "w", encoding="utf-8") as tf:
            tf.write("ok")
        os.remove(test_p)
        return "/var/data/apex_clean_engine_state.json"
    except Exception:
        return "apex_clean_engine_state.json"


STATE_FILE = _resolve_state_file_path()


def _resolve_tax_archive_dir() -> str:
    """Persistent monthly tax archive directory (overrideable for the host volume)."""
    configured = os.getenv("APEX_TAX_ARCHIVE_DIR", "").strip()
    candidates = [configured] if configured else ["/var/data/apex_tax_archive"]
    # If /var/data is not mounted/writable, keep archives beside the state file.
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), "apex_tax_archive"))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, ".write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return candidate
        except Exception:
            continue
    # Return intended persistent location; archive writes will report a visible error.
    return candidates[0] if candidates and candidates[0] else "/var/data/apex_tax_archive"


TAX_ARCHIVE_DIR = _resolve_tax_archive_dir()

# --- JEDNORAZOVY UPLNY CISTY START DEMO TESTOVANIA ---
# Set APEX_FRESH_DEMO_RESET=1 on Render. Reset version 2 also removes legacy state/archive names.
# The persistent marker prevents deleting newly-created test data on later restarts.
APEX_FRESH_DEMO_RESET = os.getenv("APEX_FRESH_DEMO_RESET", "0").strip() == "1"
FRESH_DEMO_START_MS = 0
FRESH_DEMO_RESET_VERSION = 4


def _fresh_demo_marker_path() -> str:
    return STATE_FILE + ".fresh_demo_start.json"


def prepare_fresh_demo_start():
    """One-time destructive reset of APEX-local DEMO records; never touches OKX exchange history."""
    global FRESH_DEMO_START_MS, IS_BOT_ACTIVE
    if not APEX_FRESH_DEMO_RESET:
        return
    if OKX_ACCOUNT_MODE != "DEMO":
        raise RuntimeError("Čistý DEMO reset je povolený iba pri OKX_SIMULATED=1.")

    marker_path = _fresh_demo_marker_path()
    marker = {}
    if os.path.isfile(marker_path):
        try:
            with open(marker_path, "r", encoding="utf-8") as f:
                marker = json.load(f)
            if (int(marker.get("reset_version") or 0) >= FRESH_DEMO_RESET_VERSION
                    and int(marker.get("start_ms") or 0) > 0):
                FRESH_DEMO_START_MS = int(marker["start_ms"])
                # Keep the engine paused on every restart until the operator explicitly starts it.
                IS_BOT_ACTIVE = False
                return
        except Exception as exc:
            raise RuntimeError(f"Marker čistého DEMO štartu sa nedá bezpečne načítať: {exc}") from exc

    # The current state plus the legacy filename seen in earlier APEX deployments.
    # These snapshots contain positions, closed trades, fills, movements and stored logs.
    state_paths = {
        STATE_FILE,
        STATE_FILE + ".tmp",
        "/var/data/apex_ai_bot_state.json",
        "/var/data/apex_ai_bot_state.json.tmp",
        "/var/data/apex_clean_engine_state.json",
        "/var/data/apex_clean_engine_state.json.tmp",
    }
    for path in state_paths:
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
        except FileNotFoundError:
            pass

    # Remove APEX archives and legacy BILLS_*.csv/json files from the dedicated archive folder.
    # Unrelated files and subdirectories are deliberately preserved.
    if os.path.isdir(TAX_ARCHIVE_DIR):
        for name in os.listdir(TAX_ARCHIVE_DIR):
            upper = name.upper()
            if (upper.startswith(("APEX_", ".APEX_", "BILLS_"))):
                path = os.path.join(TAX_ARCHIVE_DIR, name)
                if os.path.isfile(path) or os.path.islink(path):
                    os.remove(path)

    # Explicitly reset all in-memory record collections before the app loads persisted state.
    for collection_name in (
        "ACTIVE_TRADES", "PENDING_BUY_ORDERS", "CLOSED_TRADES_HISTORY",
        "ACCOUNTING_LEDGER", "ACCOUNTING_MOVEMENTS", "SYSTEM_LOG_ENTRIES",
        "SYSTEM_LOG_24H_ENTRIES", "SYSTEM_LOGS", "LAST_TRADE_TIME",
        "LAST_EXECUTED_SIGNAL_CANDLE_TS", "LAST_EXECUTED_SELL_CANDLE_TS",
        "AWAITING_FRESH_BUY_AFTER_EXIT", "RSI_WAS_BELOW_BUY_LEVEL",
        "DEMO_REJECTED_COOLDOWN", "MARKET_SCANNER_CACHE", "LAST_BLOCK_LOG_TS",
        "_BALANCE_CACHE",
    ):
        collection = globals().get(collection_name)
        if hasattr(collection, "clear"):
            collection.clear()

    FRESH_DEMO_START_MS = int(time.time() * 1000)
    # Start paused: no new DEMO order can be placed until the user explicitly enables the bot.
    IS_BOT_ACTIVE = False
    marker = {
        "mode": "DEMO",
        "reset_version": FRESH_DEMO_RESET_VERSION,
        "start_ms": FRESH_DEMO_START_MS,
        "start_utc": datetime.fromtimestamp(
            FRESH_DEMO_START_MS / 1000.0, tz=timezone.utc
        ).isoformat().replace("+00:00", "Z"),
        "note": "All APEX-local DEMO state, trades, logs and archives reset; OKX exchange history is not deleted.",
    }
    _atomic_write_text(marker_path, json.dumps(marker, ensure_ascii=False, indent=2))
    print(
        f"[APEX ZERO DEMO START] Lokálny stav, pozície, obchody, logy a archívy APEX vymazané; "
        f"nová synchronizácia od {marker['start_utc']}. OKX história a zostatok zostávajú na burze.",
        flush=True,
    )


LOG_RETENTION_SEC = 2 * 3600
LOG_24H_RETENTION_SEC = 24 * 3600
BALANCE_CACHE_TTL_SEC = 15.0
_BALANCE_429_BACKOFF_UNTIL = 0.0

ALLOWED_TIMEFRAMES = ["3m", "5m", "8m", "10m", "15m", "20m", "30m", "45m", "1h", "2h", "4h"]
SUB_15M_TIMEFRAMES = {"3m", "5m", "8m", "10m"}
ALLOWED_BUDGET_CAPS = [500, 1000, 2000, 3000, 5000, 10000]

EXCLUDED_SYMBOLS = {
    "BTC-USDC", "ETH-USDC",
    "USDT-USDC", "DAI-USDC", "FDUSD-USDC",
    "ZEC-USDC", "ENA-USDC", "LIT-USDC", "CT-USDC",
    "XMSTR-USDC", "XSOXL-USDC", "XANT-USDC",
    "HYPE-USDC", "TAO-USDC", "XRP-USDC",
    "XNVDA-USDC", "RENDER-USDC", "XVID-USDC", "PEPE-USDC",
    "XSKHY-USDC",
}
DEMO_REJECTED_COOLDOWN: dict[str, float] = {}
DEMO_REJECTED_COOLDOWN_SEC = 1800.0
_INSTRUMENT_TICK_CACHE: dict[str, float] = {}

# --- GLOBALNY STAV BOTA ---
IS_BOT_ACTIVE = True
CURRENT_TIMEFRAME = "15M"
CURRENT_STAGE = f"STAV: RSI Long Engine pripraveny (Live OKX sviecky + {OKX_ACCOUNT_MODE} exekucia)..."
LAST_BALANCE_ERROR_LOG_TS = 0.0
LAST_BLOCK_LOG_TS: dict[str, float] = {}
ACTIVE_BALANCE_CCY = "USDC"
_BALANCE_CACHE: dict[str, tuple[float, float, str]] = {}
LAST_LOG_PRUNE_STR = "--"

INITIAL_TOP_SYMBOLS = [
    "SOL-USDC", "SUI-USDC", "DOGE-USDC", "ADA-USDC",
    "AVAX-USDC", "LINK-USDC", "TON-USDC", "NEAR-USDC",
    "APT-USDC", "TRX-USDC", "LTC-USDC",
    "AAVE-USDC", "UNI-USDC", "POL-USDC", "TIA-USDC",
    "PUMP-USDC"
]
TOP_LIQUID_SYMBOLS: list[str] = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS]

ACTIVE_TRADES: dict[str, dict] = {}
# Neuzavreté BUY objednávky: blokujú opakované zadanie, kým OKX nepotvrdí konečný stav.
PENDING_BUY_ORDERS: dict[str, dict] = {}
LAST_TRADE_TIME: dict[str, float] = {}
LAST_EXECUTED_SIGNAL_CANDLE_TS: dict[str, str] = {}
LAST_EXECUTED_SELL_CANDLE_TS: dict[str, str] = {}
AWAITING_FRESH_BUY_AFTER_EXIT: dict[str, bool] = {}
RSI_WAS_BELOW_BUY_LEVEL: dict[str, bool] = {}
CLOSED_TRADES_HISTORY: list[dict] = []
ACCOUNTING_LEDGER: list[dict] = []
ACCOUNTING_MOVEMENTS: list[dict] = []  # deposits, withdrawals and internal transfers; not spot trades
MARKET_SCANNER_CACHE: dict[str, dict] = {}
SYSTEM_LOG_ENTRIES: list[dict] = []
SYSTEM_LOG_24H_ENTRIES: list[dict] = []
SYSTEM_LOGS: list[str] = []
trade_lock = asyncio.Lock()

SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    # Maximum permitted DEMO limit price above the current OKX LIVE best ask.
    # This is NOT a deviation check against the signal candle close.
    "demo_live_max_ask_premium_pct": 0.10,
    # Minimálne 95 % plánovaného množstva musí IOC BUY naplniť, inak sa pozícia
    # označí na okamžitý unwind; stratégia RSI/HMA sa tým nemení.
    "min_buy_fill_pct": 95.0,
    "compounding_enabled": False,
    "reentry_cooldown_sec": 900,
    "require_fresh_buy_after_exit": True,
    "simulate_fees": True,
    "taker_fee_pct": 0.10,
    "candle_type": "normal",
    "rsi_enabled": True,
    "rsi_len": 14,
    "rsi_buy_level": 40.0,
    "rsi_buy1_enabled": True,
    "rsi_buy1_level": 30.0,
    "rsi_buy2_enabled": True,
    "rsi_buy2_level": 40.0,
    "rsi_buy3_enabled": True,
    "rsi_buy3_level": 50.0,
    "rsi_sell_level": 60.0,
    "rsi_only_confirmed": True,
    "rsi_sell_exit_enabled": True,
    "rsi_sell_exit_migrated_v2": True,
    "rsi_smooth_enabled": False,
    "rsi_smooth_type": "EMA",
    "rsi_smooth_mode": "NONE",
    "rsi_smooth_len": 3,
    "hma_enabled": False,
    "hma_period": 65,
    "ma_type": "HMA",
    "ma_period": 65,
    "ma_source": "close",
    "ma_slope_bars": 1,
    "ma_require_price_pos": True,
    "ma_neutral_zone": False,
    "rsi_15m_filter_enabled": False,
    "operator_notes": "",
    "sl_enabled": True,
    "sl_pct": 1.2,
    "candle_sl_enabled": False,
    "candle_sl_lookback": 2,
    "ttp_enabled": True,
    "ttp_lock_pct": 1.0,
    "ttp_trail_pct": 0.35,
    "be_enabled": True,
    "be_activation_pct": 0.6,
    "be_reserve_pct": 0.45,
}

# APEX 8.12 strategy preset: re-applied after loading persisted state on EVERY startup.
# This intentionally resets strategy defaults while leaving accounting/execution modules untouched.
APEX_812_STRATEGY_DEFAULTS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "reentry_cooldown_sec": 900,
    "require_fresh_buy_after_exit": True,
    "simulate_fees": True,
    "taker_fee_pct": 0.10,
    "candle_type": "normal",
    "rsi_enabled": True,
    "rsi_len": 14,
    "rsi_buy_level": 40.0,
    "rsi_buy1_enabled": True,
    "rsi_buy1_level": 30.0,
    "rsi_buy2_enabled": True,
    "rsi_buy2_level": 40.0,
    "rsi_buy3_enabled": True,
    "rsi_buy3_level": 50.0,
    "rsi_sell_level": 60.0,
    "rsi_only_confirmed": True,
    "rsi_sell_exit_enabled": True,
    "rsi_sell_exit_migrated_v2": True,
    "rsi_smooth_enabled": False,
    "rsi_smooth_type": "EMA",
    "rsi_smooth_mode": "NONE",
    "rsi_smooth_len": 3,
    # HMA and 15M confirmation remain separate optional protections, not 8.12 core logic.
    "hma_enabled": False,
    "hma_period": 65,
    "ma_type": "HMA",
    "ma_period": 65,
    "ma_source": "close",
    "ma_slope_bars": 1,
    "ma_require_price_pos": True,
    "ma_neutral_zone": False,
    "rsi_15m_filter_enabled": False,
    # Preserve the separately requested manual Break-Even protection.
    "be_enabled": True,
    "be_activation_pct": 0.60,
    "be_reserve_pct": 0.45,
    "sl_enabled": True,
    "sl_pct": 1.20,
    "candle_sl_enabled": False,
    "candle_sl_lookback": 2,
    "ttp_enabled": True,
    "ttp_lock_pct": 1.00,
    "ttp_trail_pct": 0.35,
}

def apply_812_strategy_defaults():
    """Force the approved 8.12 strategy profile after every persisted-state load."""
    global CURRENT_TIMEFRAME
    SETTINGS.update(APEX_812_STRATEGY_DEFAULTS)
    CURRENT_TIMEFRAME = "15M"




def safe_float(val, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except Exception:
        return default


def get_active_buy_zones() -> list[tuple[str, float]]:
    zones: list[tuple[str, float]] = []
    if bool(SETTINGS.get("rsi_buy1_enabled", True)):
        zones.append(("BUY1", safe_float(SETTINGS.get("rsi_buy1_level"), 30.0)))
    if bool(SETTINGS.get("rsi_buy2_enabled", True)):
        zones.append(("BUY2", safe_float(SETTINGS.get("rsi_buy2_level"), 40.0)))
    if bool(SETTINGS.get("rsi_buy3_enabled", True)):
        zones.append(("BUY3", safe_float(SETTINGS.get("rsi_buy3_level"), 50.0)))
    zones.sort(key=lambda item: item[1])
    return zones


def get_sk_now() -> datetime:
    try:
        sk_tz = ZoneInfo("Europe/Bratislava")
    except Exception:
        sk_tz = timezone(timedelta(hours=1))
    return datetime.now(sk_tz)


def get_sk_time_str() -> str:
    return get_sk_now().strftime("%H:%M:%S")


def _detect_log_category_and_symbol(msg: str) -> tuple[str, str]:
    upper = msg.upper()
    sym = "SYS"
    for token in TOP_LIQUID_SYMBOLS + ["BTC-USDC", "ETH-USDC"]:
        base = token.split("-")[0]
        if token in upper or f" {base} " in f" {upper} " or f" {base}-" in f" {upper} ":
            sym = token
            break
    if any(k in upper for k in ["CHYBA", "ZLYHAL", "ODMIETNUTY", "VYNIMKA", "POZOR"]):
        cat = "ERROR"
    elif any(k in upper for k in ["NAKUP", "UZAVRETA POZICIA", "PREDAJ", "BUY", "SELL"]):
        cat = "TRADE"
    elif any(k in upper for k in ["BLOK", "POZASTAVENY", "ZABLOKOVANY", "PAUZA", "ZAKAZ"]):
        cat = "FILTER"
    else:
        cat = "INFO"
    return cat, sym


def _prune_old_logs(now_ts: float | None = None):
    global LAST_LOG_PRUNE_STR
    ref_ts = time.time() if now_ts is None else now_ts
    cutoff_2h = ref_ts - LOG_RETENTION_SEC
    cutoff_24h = ref_ts - LOG_24H_RETENTION_SEC
    before_len = len(SYSTEM_LOG_ENTRIES)
    SYSTEM_LOG_ENTRIES[:] = [
        entry for entry in SYSTEM_LOG_ENTRIES
        if safe_float(entry.get("ts"), 0.0) >= cutoff_2h
    ]
    SYSTEM_LOG_24H_ENTRIES[:] = [
        entry for entry in SYSTEM_LOG_24H_ENTRIES
        if safe_float(entry.get("ts"), 0.0) >= cutoff_24h
    ]
    if len(SYSTEM_LOG_ENTRIES) != before_len:
        LAST_LOG_PRUNE_STR = get_sk_time_str()
    SYSTEM_LOGS[:] = [entry["line"] for entry in SYSTEM_LOG_ENTRIES[:200]]


def _ensure_parent_dir(file_path: str):
    parent = os.path.dirname(file_path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _accounting_row_key(row: dict) -> tuple[str, str, str, str, str, str]:
    """Stable idempotency key: account + instrument + OKX tradeId.

    tradeId is the execution identity; ordId is retained as a relationship, not
    used to split or duplicate a fill. Legacy order summaries keep their old key.
    """
    trade_id = str(row.get("OKX_Trade_ID", row.get("tradeId", "")) or "")
    if trade_id:
        return (
            "FILL", str(row.get("account_mode", OKX_ACCOUNT_MODE)).upper(),
            str(row.get("symbol", row.get("instId", ""))).upper(), trade_id, "", "",
        )
    return (
        "ORDER", str(row.get("account_mode", OKX_ACCOUNT_MODE)).upper(),
        str(row.get("side", "")).upper(), str(row.get("symbol", "")),
        str(row.get("OKX_Order_ID", "")), str(row.get("Client_Order_ID", "")),
    )


def _tax_month_for_row(row: dict) -> str:
    raw = str(row.get("UTC_Time", "") or "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m")


def _build_tax_csv_content(rows: list[dict]) -> str:
    output = io.StringIO(newline="")
    fieldnames = [
        "Date (UTC)", "Integration Name", "Label",
        "Outgoing Asset", "Outgoing Amount",
        "Incoming Asset", "Incoming Amount",
        "Fee Asset", "Fee Amount", "Trx. ID", "Comments",
        "Type", "Asset", "OKX_Order_ID", "Client_Order_ID", "UTC_Time",
        "Quantity", "Net_Base_Qty", "Price", "Fee", "Fee_Currency",
        "Quote_Fee", "Quote_Value", "Account_Mode", "Source", "Reason",
        "OKX_Trade_ID", "OKX_Bill_ID", "Exec_Type", "Fee_Rate",
        "Trade_Quote_Currency", "Fill_Time_Ms", "OKX_Sub_Type",
        "Fee_Valuation_Status", "Accounting_Status",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for item in rows:
        side = str(item.get("side", "")).upper()
        symbol = str(item.get("symbol", ""))
        base_ccy, quote_ccy = (symbol.split("-", 1) + [""])[:2]
        qty = safe_float(item.get("quantity"), 0.0)
        price = safe_float(item.get("price"), 0.0)
        gross_quote = safe_float(item.get("gross_quote_value"), qty * price)
        fee = safe_float(item.get("fee"), 0.0)
        fee_ccy = str(item.get("fee_ccy", ""))
        utc_time = str(item.get("UTC_Time", ""))
        try:
            dt_utc = datetime.fromisoformat(utc_time.replace("Z", "+00:00")).astimezone(timezone.utc)
            blockpit_date = dt_utc.strftime("%d.%m.%Y %H:%M:%S")
        except (TypeError, ValueError):
            blockpit_date = ""
        if side == "BUY":
            outgoing_asset, outgoing_amount = quote_ccy, gross_quote
            incoming_asset, incoming_amount = base_ccy, qty
        else:
            outgoing_asset, outgoing_amount = base_ccy, qty
            incoming_asset, incoming_amount = quote_ccy, gross_quote
        writer.writerow({
            "Date (UTC)": blockpit_date,
            "Integration Name": BLOCKPIT_INTEGRATION_NAME,
            "Label": "Trade",
            "Outgoing Asset": outgoing_asset,
            "Outgoing Amount": outgoing_amount,
            "Incoming Asset": incoming_asset,
            "Incoming Amount": incoming_amount,
            "Fee Asset": fee_ccy,
            "Fee Amount": abs(fee),
            "Trx. ID": item.get("OKX_Trade_ID") or item.get("OKX_Order_ID", ""),
            "Comments": f"OKX_Order_ID={item.get('OKX_Order_ID', '')}; Client_Order_ID={item.get('Client_Order_ID', '')}; Account={item.get('account_mode', OKX_ACCOUNT_MODE)}; Source={item.get('source', '')}; Reason={item.get('reason', '')}",
            "Type": side,
            "Asset": symbol,
            "OKX_Order_ID": item.get("OKX_Order_ID", ""),
            "Client_Order_ID": item.get("Client_Order_ID", ""),
            "UTC_Time": utc_time,
            "Quantity": qty,
            "Net_Base_Qty": item.get("net_base_qty", 0.0),
            "Price": price,
            "Fee": fee,
            "Fee_Currency": fee_ccy,
            "Quote_Fee": item.get("quote_fee", 0.0),
            "Quote_Value": item.get("quote_value", 0.0),
            "Account_Mode": item.get("account_mode", OKX_ACCOUNT_MODE),
            "Source": item.get("source", ""),
            "Reason": item.get("reason", ""),
            "OKX_Trade_ID": item.get("OKX_Trade_ID", ""),
            "OKX_Bill_ID": item.get("OKX_Bill_ID", ""),
            "Exec_Type": item.get("exec_type", ""),
            "Fee_Rate": item.get("fee_rate", ""),
            "Trade_Quote_Currency": item.get("trade_quote_ccy", quote_ccy),
            "Fill_Time_Ms": item.get("fillTime", ""),
            "OKX_Sub_Type": item.get("sub_type", ""),
            "Fee_Valuation_Status": item.get("fee_valuation_status", ""),
            "Accounting_Status": item.get("accounting_status", "CONFIRMED_OKX_FILL" if item.get("OKX_Trade_ID") else "LEGACY_ORDER_SUMMARY"),
        })
    return "\ufeff" + output.getvalue()


def _atomic_write_text(path: str, content: str):
    _ensure_parent_dir(path)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def _write_monthly_tax_archive_batch(rows: list[dict]):
    """Merge a batch of confirmed fills and write each affected month once."""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if isinstance(row, dict):
            grouped.setdefault(_tax_month_for_row(row), []).append(row)
    if not grouped:
        return
    os.makedirs(TAX_ARCHIVE_DIR, exist_ok=True)
    for month, incoming in grouped.items():
        json_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_{month}.json")
        csv_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_{month}.csv")
        month_rows = []
        if os.path.isfile(json_path):
            with open(json_path, "r", encoding="utf-8") as f:
                existing_payload = json.load(f)
            if isinstance(existing_payload, dict) and isinstance(existing_payload.get("trades"), list):
                month_rows = [x for x in existing_payload["trades"] if isinstance(x, dict)]
        known = {_accounting_row_key(x) for x in month_rows}
        for row in incoming:
            key = _accounting_row_key(row)
            if key not in known:
                month_rows.append(row)
                known.add(key)
        month_rows.sort(key=lambda x: str(x.get("UTC_Time", "")))
        payload = {
            "archive": "APEX OKX monthly accounting",
            "month_utc": month,
            "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "trade_count": len(month_rows),
            "trades": month_rows,
        }
        _atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2))
        _atomic_write_text(csv_path, _build_tax_csv_content(month_rows))


def _write_monthly_tax_archive(row: dict):
    """Backward-compatible single-row wrapper."""
    _write_monthly_tax_archive_batch([row])


def _load_tax_archives_into_ledger():
    """Restore monthly archived fills after restart and merge without duplicates."""
    try:
        os.makedirs(TAX_ARCHIVE_DIR, exist_ok=True)
        existing = {_accounting_row_key(x) for x in ACCOUNTING_LEDGER if isinstance(x, dict)}
        for name in sorted(os.listdir(TAX_ARCHIVE_DIR)):
            if not (name.startswith("APEX_OKX_") and name.endswith(".json")):
                continue
            path = os.path.join(TAX_ARCHIVE_DIR, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                rows = payload.get("trades", []) if isinstance(payload, dict) else []
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if isinstance(row, dict) and _accounting_row_key(row) not in existing:
                        ACCOUNTING_LEDGER.append(row)
                        existing.add(_accounting_row_key(row))
            except Exception as exc:
                log_event(f"CHYBA čítania daňového archívu {name}: {exc}")
    except Exception as exc:
        log_event(f"CHYBA obnovy daňového archívu: {exc}")


def _backfill_monthly_tax_archives():
    """Backfill legacy ledger rows in one write per month, preserving archived fills."""
    try:
        rows_by_month = {}
        for row in ACCOUNTING_LEDGER:
            if isinstance(row, dict):
                month = _tax_month_for_row(row)
                rows_by_month.setdefault(month, []).append(row)

        os.makedirs(TAX_ARCHIVE_DIR, exist_ok=True)
        for month, ledger_rows in rows_by_month.items():
            json_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_{month}.json")
            csv_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_{month}.csv")
            month_rows = []
            if os.path.isfile(json_path):
                try:
                    with open(json_path, "r", encoding="utf-8") as f:
                        payload = json.load(f)
                    if isinstance(payload, dict) and isinstance(payload.get("trades"), list):
                        month_rows = [x for x in payload["trades"] if isinstance(x, dict)]
                except Exception as exc:
                    log_event(f"CHYBA čítania archívu pri doplnení {month}: {exc}")
                    continue

            known = {_accounting_row_key(x) for x in month_rows}
            added = False
            for row in ledger_rows:
                key = _accounting_row_key(row)
                if key not in known:
                    month_rows.append(row)
                    known.add(key)
                    added = True

            # Existing complete archives are left untouched. Missing CSV files are rebuilt.
            if added or not os.path.isfile(json_path) or not os.path.isfile(csv_path):
                month_rows.sort(key=lambda x: str(x.get("UTC_Time", "")))
                payload = {
                    "archive": "APEX OKX monthly accounting",
                    "month_utc": month,
                    "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "trade_count": len(month_rows),
                    "trades": month_rows,
                }
                _atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2))
                _atomic_write_text(csv_path, _build_tax_csv_content(month_rows))
    except Exception as exc:
        log_event(f"CHYBA DOPLNENIA MESAČNÝCH DAŇOVÝCH ARCHÍVOV: {exc}")



def _movement_row_key(row: dict) -> tuple[str, str]:
    return (str(row.get("movement_type", "")), str(row.get("movement_id", "")))


def _movement_time_utc(ts_value: str | int | None) -> str:
    try:
        raw = int(str(ts_value))
        # OKX asset history timestamps are milliseconds.
        return datetime.fromtimestamp(raw / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return ""


def _write_monthly_movement_archive_batch(rows: list[dict]):
    """Merge a batch of movements and write each affected month once."""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if isinstance(row, dict):
            month = _tax_month_for_row({"UTC_Time": row.get("UTC_Time", "")})
            grouped.setdefault(month, []).append(row)
    if not grouped:
        return
    os.makedirs(TAX_ARCHIVE_DIR, exist_ok=True)
    fields = ["Date (UTC)", "Movement_Type", "Asset", "Amount", "Fee", "Fee_Asset", "Status", "Movement_ID", "Transaction_ID", "OKX_Type", "Account_Mode", "Source", "UTC_Time"]
    for month, incoming in grouped.items():
        json_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_MOVEMENTS_{month}.json")
        csv_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_MOVEMENTS_{month}.csv")
        month_rows = []
        if os.path.isfile(json_path):
            with open(json_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, dict) and isinstance(payload.get("movements"), list):
                month_rows = [x for x in payload["movements"] if isinstance(x, dict)]
        known = {_movement_row_key(x) for x in month_rows}
        for row in incoming:
            key = _movement_row_key(row)
            if key not in known:
                month_rows.append(row)
                known.add(key)
        month_rows.sort(key=lambda x: str(x.get("UTC_Time", "")))
        payload = {
            "archive": "APEX OKX non-trade account movements",
            "month_utc": month,
            "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "movement_count": len(month_rows),
            "movements": month_rows,
        }
        _atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2))
        out = io.StringIO(newline="")
        writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for item in month_rows:
            try:
                dt = datetime.fromisoformat(str(item.get("UTC_Time", "")).replace("Z", "+00:00")).astimezone(timezone.utc)
                display_dt = dt.strftime("%d.%m.%Y %H:%M:%S")
            except Exception:
                display_dt = ""
            writer.writerow({
                "Date (UTC)": display_dt,
                "Movement_Type": item.get("movement_type", ""),
                "Asset": item.get("asset", ""),
                "Amount": item.get("amount", ""),
                "Fee": item.get("fee", ""),
                "Fee_Asset": item.get("fee_asset", ""),
                "Status": item.get("status", ""),
                "Movement_ID": item.get("movement_id", ""),
                "Transaction_ID": item.get("transaction_id", ""),
                "OKX_Type": item.get("okx_type", ""),
                "Account_Mode": item.get("account_mode", OKX_ACCOUNT_MODE),
                "Source": item.get("source", "OKX_API"),
                "UTC_Time": item.get("UTC_Time", ""),
            })
        _atomic_write_text(csv_path, "\ufeff" + out.getvalue())


def _write_monthly_movement_archive(row: dict):
    """Backward-compatible single-row wrapper."""
    _write_monthly_movement_archive_batch([row])


def append_accounting_movements(rows: list[dict]) -> int:
    if not rows:
        return 0
    existing = {_movement_row_key(x) for x in ACCOUNTING_MOVEMENTS if isinstance(x, dict)}
    added_rows = []
    for row in rows:
        key = _movement_row_key(row)
        if not key[1] or key in existing:
            continue
        ACCOUNTING_MOVEMENTS.append(row)
        existing.add(key)
        added_rows.append(row)
    if len(ACCOUNTING_MOVEMENTS) > 20000:
        del ACCOUNTING_MOVEMENTS[:-20000]
    if added_rows:
        try:
            _write_monthly_movement_archive_batch(added_rows)
        except Exception as exc:
            log_event(f"CHYBA uloženia archívu pohybov OKX: {exc}", persist=True)
    return len(added_rows)


async def _fetch_asset_history(path: str, kind: str, days_back: int = 90) -> list[dict] | None:
    """Fetch deposit/withdrawal history. None means incomplete/error; [] means complete empty."""
    start_ms = int((time.time() - max(1, days_back) * 86400) * 1000)
    if FRESH_DEMO_START_MS > 0:
        start_ms = max(start_ms, FRESH_DEMO_START_MS)
    after = ""
    collected: list[dict] = []
    for _ in range(100):
        query_params = {"limit": "100"}
        if after:
            query_params["after"] = after
        query = urllib.parse.urlencode(query_params)
        response = await okx_request("GET", f"{path}?{query}")
        if response.get("code") != "0":
            log_event(f"OKX {kind}: načítanie histórie zlyhalo ({response.get('msg')}).", persist=True)
            return None
        data = response.get("data") or []
        collected.extend(data)
        if len(data) < 100:
            break
        oldest_ts = safe_float(data[-1].get("ts"), 0.0)
        if oldest_ts and oldest_ts < start_ms:
            break
        next_after = str(data[-1].get("ts") or "")
        if not next_after or next_after == after:
            log_event(f"OKX {kind}: stránkovanie histórie sa nedokončilo; tento cyklus sa nezapíše.", persist=True)
            return None
        after = next_after
        await asyncio.sleep(0.22)
    else:
        log_event(f"OKX {kind}: prekročený limit stránkovania; tento cyklus sa nezapíše.", persist=True)
        return None
    # API returns newest first. Keep only the requested window and unique IDs.
    unique = {}
    for item in collected:
        ts = safe_float(item.get("ts"), 0.0)
        if ts and ts < start_ms:
            continue
        ident = str(item.get("depId") or item.get("wdId") or item.get("id") or item.get("txId") or "")
        if ident:
            unique[ident] = item
    return list(unique.values())


async def sync_recent_account_movements(days_back: int = 90) -> int:
    """Capture external deposits/withdrawals and internal transfers, separate from trades."""
    if not (OKX_API_KEY and OKX_SECRET and OKX_PASSPHRASE):
        return 0
    deposits, withdrawals = await asyncio.gather(
        _fetch_asset_history("/api/v5/asset/deposit-history", "vklady", days_back),
        _fetch_asset_history("/api/v5/asset/withdrawal-history", "výbery", days_back),
    )
    if deposits is None or withdrawals is None:
        return -1
    rows: list[dict] = []
    for item in deposits:
        state = str(item.get("state", ""))
        if state not in {"1", "2"}:
            continue
        typ = str(item.get("type", ""))
        rows.append({
            "movement_type": "INTERNAL_TRANSFER_IN" if typ == "3" else "DEPOSIT",
            "movement_id": str(item.get("depId") or item.get("txId") or ""),
            "asset": str(item.get("ccy") or ""),
            "amount": safe_float(item.get("amt"), 0.0),
            "fee": 0.0,
            "fee_asset": str(item.get("ccy") or ""),
            "status": state,
            "transaction_id": str(item.get("txId") or ""),
            "okx_type": typ,
            "related_id": str(item.get("fromWdId") or ""),
            "UTC_Time": _movement_time_utc(item.get("ts")),
            "account_mode": OKX_ACCOUNT_MODE,
            "source": "OKX_MANUAL_OR_EXTERNAL",
        })
    for item in withdrawals:
        state = str(item.get("state", ""))
        # Only completed withdrawals are movements; pending/rejected requests are not cash flows.
        if state != "2":
            continue
        typ = str(item.get("type", ""))
        rows.append({
            "movement_type": "INTERNAL_TRANSFER_OUT" if typ == "3" else "WITHDRAWAL",
            "movement_id": str(item.get("wdId") or item.get("txId") or ""),
            "asset": str(item.get("ccy") or ""),
            "amount": safe_float(item.get("amt"), 0.0),
            "fee": safe_float(item.get("fee"), 0.0),
            "fee_asset": str(item.get("feeCcy") or item.get("ccy") or ""),
            "status": state,
            "transaction_id": str(item.get("txId") or ""),
            "okx_type": typ,
            "related_id": str(item.get("clientId") or ""),
            "UTC_Time": _movement_time_utc(item.get("ts")),
            "account_mode": OKX_ACCOUNT_MODE,
            "source": "OKX_MANUAL_OR_EXTERNAL",
        })
    return append_accounting_movements(rows)


def _load_movement_archives():
    try:
        existing = {_movement_row_key(x) for x in ACCOUNTING_MOVEMENTS if isinstance(x, dict)}
        if not os.path.isdir(TAX_ARCHIVE_DIR):
            return
        for name in sorted(os.listdir(TAX_ARCHIVE_DIR)):
            if not (name.startswith("APEX_MOVEMENTS_") and name.endswith(".json")):
                continue
            with open(os.path.join(TAX_ARCHIVE_DIR, name), "r", encoding="utf-8") as f:
                payload = json.load(f)
            for row in payload.get("movements", []) if isinstance(payload, dict) else []:
                if isinstance(row, dict) and _movement_row_key(row) not in existing:
                    ACCOUNTING_MOVEMENTS.append(row)
                    existing.add(_movement_row_key(row))
    except Exception as exc:
        log_event(f"CHYBA obnovy archívu pohybov OKX: {exc}")


STATE_PERSISTENCE_OK = True


# Ukladanie z log_event(persist=True) sa spojí: najviac raz za PERSIST_MIN_INTERVAL_SEC,
# zvyšok doplní state_flush_loop(). Explicitné save_persistent_data() ukladá vždy hneď.
PERSIST_MIN_INTERVAL_SEC = 3.0
PERSIST_FLUSH_INTERVAL_SEC = 5.0
_STATE_DIRTY = False
_LAST_PERSIST_TS = 0.0


def save_persistent_data():
    global STATE_PERSISTENCE_OK, _STATE_DIRTY, _LAST_PERSIST_TS
    _STATE_DIRTY = False
    _LAST_PERSIST_TS = time.time()
    try:
        _ensure_parent_dir(STATE_FILE)
        _prune_old_logs()
        payload = {
            "settings": SETTINGS,
            "active_trades": ACTIVE_TRADES,
            "pending_buy_orders": PENDING_BUY_ORDERS,
            "last_signal_ts": LAST_EXECUTED_SIGNAL_CANDLE_TS,
            "last_sell_signal_ts": LAST_EXECUTED_SELL_CANDLE_TS,
            "awaiting_fresh_buy_after_exit": AWAITING_FRESH_BUY_AFTER_EXIT,
            "rsi_was_below_buy_level": RSI_WAS_BELOW_BUY_LEVEL,
            "history": CLOSED_TRADES_HISTORY[:100],
            "accounting_ledger": ACCOUNTING_LEDGER[-10000:],
            "accounting_movements": ACCOUNTING_MOVEMENTS[-20000:],
            "logs": SYSTEM_LOGS[:100],
            "log_entries": SYSTEM_LOG_ENTRIES[:100],
            "log_entries_24h": SYSTEM_LOG_24H_ENTRIES[:800],
        }
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, STATE_FILE)
        STATE_PERSISTENCE_OK = True
    except Exception as exc:
        STATE_PERSISTENCE_OK = False
        _STATE_DIRTY = True
        # Do not call log_event here: it can call save_persistent_data recursively.
        print(f"[APEX CRITICAL] Uloženie stavu zlyhalo: {type(exc).__name__}: {exc}", flush=True)


def load_persistent_data():
    global SETTINGS, ACTIVE_TRADES, PENDING_BUY_ORDERS, LAST_EXECUTED_SIGNAL_CANDLE_TS, LAST_EXECUTED_SELL_CANDLE_TS, AWAITING_FRESH_BUY_AFTER_EXIT, RSI_WAS_BELOW_BUY_LEVEL, CLOSED_TRADES_HISTORY, ACCOUNTING_LEDGER, ACCOUNTING_MOVEMENTS, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
    try:
        if not os.path.exists(STATE_FILE):
            apply_812_strategy_defaults()
            return
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return
        saved_settings = payload.get("settings")
        if isinstance(saved_settings, dict):
            for k, v in saved_settings.items():
                if k in SETTINGS:
                    SETTINGS[k] = v
            if not saved_settings.get("rsi_sell_exit_migrated_v2", False):
                SETTINGS["rsi_sell_exit_enabled"] = True
                SETTINGS["rsi_sell_exit_migrated_v2"] = True
            if str(SETTINGS.get("candle_type", "normal")).lower() not in {"normal", "heikin_ashi"}:
                SETTINGS["candle_type"] = "normal"
            # Legacy settings remain readable; new mode selector mirrors Pine's NONE/SMA/EMA/RMA.
            if "rsi_smooth_mode" not in saved_settings:
                SETTINGS["rsi_smooth_mode"] = (str(SETTINGS.get("rsi_smooth_type", "EMA")).upper()
                                                if SETTINGS.get("rsi_smooth_enabled", False) else "NONE")
            if str(SETTINGS.get("rsi_smooth_mode", "SMA")).upper() not in {"NONE", "SMA", "EMA", "RMA"}:
                SETTINGS["rsi_smooth_mode"] = "SMA"
            SETTINGS["rsi_smooth_type"] = SETTINGS["rsi_smooth_mode"] if SETTINGS["rsi_smooth_mode"] != "NONE" else "SMA"
            SETTINGS["rsi_smooth_enabled"] = SETTINGS["rsi_smooth_mode"] != "NONE"
            SETTINGS["rsi_smooth_len"] = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
            SETTINGS["hma_enabled"] = bool(SETTINGS.get("hma_enabled", False))
            valid_ma_types = {"SMA", "EMA", "HMA", "WMA", "TMA", "RMA", "DEMA", "TEMA", "VWMA"}
            if str(SETTINGS.get("ma_type", "HMA")).upper() not in valid_ma_types:
                SETTINGS["ma_type"] = "HMA"
            SETTINGS["ma_period"] = max(2, min(500, int(safe_float(SETTINGS.get("ma_period"), SETTINGS.get("hma_period", 65)))))
            SETTINGS["hma_period"] = SETTINGS["ma_period"]
            if str(SETTINGS.get("ma_source", "close")).lower() not in {"open", "high", "low", "close", "hl2", "hlc3", "ohlc4"}:
                SETTINGS["ma_source"] = "close"
            SETTINGS["ma_slope_bars"] = max(1, min(10, int(safe_float(SETTINGS.get("ma_slope_bars"), 1))))
            SETTINGS["ma_require_price_pos"] = bool(SETTINGS.get("ma_require_price_pos", True))
            SETTINGS["ma_neutral_zone"] = bool(SETTINGS.get("ma_neutral_zone", False))
            SETTINGS["rsi_15m_filter_enabled"] = bool(SETTINGS.get("rsi_15m_filter_enabled", False))
            SETTINGS["operator_notes"] = str(SETTINGS.get("operator_notes") or "")
            SETTINGS["rsi_buy1_enabled"] = bool(SETTINGS.get("rsi_buy1_enabled", True))
            SETTINGS["rsi_buy2_enabled"] = bool(SETTINGS.get("rsi_buy2_enabled", True))
            SETTINGS["rsi_buy3_enabled"] = bool(SETTINGS.get("rsi_buy3_enabled", True))
            SETTINGS["rsi_buy1_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy1_level"), 30.0)))
            SETTINGS["rsi_buy2_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy2_level"), 40.0)))
            SETTINGS["rsi_buy3_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy3_level"), 50.0)))
            SETTINGS["candle_sl_enabled"] = bool(SETTINGS.get("candle_sl_enabled", False))
            SETTINGS["candle_sl_lookback"] = max(1, min(3, int(safe_float(SETTINGS.get("candle_sl_lookback"), 2))))
            SETTINGS["be_enabled"] = bool(SETTINGS.get("be_enabled", True))
            SETTINGS["be_activation_pct"] = max(0.05, min(50.0, safe_float(SETTINGS.get("be_activation_pct"), 0.6)))
            SETTINGS["be_reserve_pct"] = max(0.0, min(10.0, safe_float(SETTINGS.get("be_reserve_pct"), 0.45)))
            # Migration: the previous build used 50%; enforce the approved 95% minimum
            # even when an older persistent state still contains the former value.
            SETTINGS["min_buy_fill_pct"] = max(95.0, min(100.0, safe_float(SETTINGS.get("min_buy_fill_pct"), 95.0)))
            # Do not migrate by numeric value: 0.10% is a valid user-selected
            # reserve. Missing legacy values already receive the 0.45% default above.
        saved_active = payload.get("active_trades")
        if isinstance(saved_active, dict):
            ACTIVE_TRADES.clear()
            ACTIVE_TRADES.update(saved_active)
        saved_pending_buys = payload.get("pending_buy_orders")
        if isinstance(saved_pending_buys, dict):
            PENDING_BUY_ORDERS.clear()
            PENDING_BUY_ORDERS.update(saved_pending_buys)
        saved_sig_ts = payload.get("last_signal_ts")
        if isinstance(saved_sig_ts, dict):
            LAST_EXECUTED_SIGNAL_CANDLE_TS.clear()
            LAST_EXECUTED_SIGNAL_CANDLE_TS.update(saved_sig_ts)
        saved_sell_sig_ts = payload.get("last_sell_signal_ts")
        if isinstance(saved_sell_sig_ts, dict):
            LAST_EXECUTED_SELL_CANDLE_TS.clear()
            LAST_EXECUTED_SELL_CANDLE_TS.update(saved_sell_sig_ts)
        saved_await_fresh = payload.get("awaiting_fresh_buy_after_exit")
        if isinstance(saved_await_fresh, dict):
            AWAITING_FRESH_BUY_AFTER_EXIT.clear()
            AWAITING_FRESH_BUY_AFTER_EXIT.update({str(k): bool(v) for k, v in saved_await_fresh.items()})
        saved_below_buy = payload.get("rsi_was_below_buy_level")
        if isinstance(saved_below_buy, dict):
            RSI_WAS_BELOW_BUY_LEVEL.clear()
            RSI_WAS_BELOW_BUY_LEVEL.update({str(k): bool(v) for k, v in saved_below_buy.items()})
        saved_history = payload.get("history")
        if isinstance(saved_history, list):
            CLOSED_TRADES_HISTORY[:] = saved_history[:200]
        saved_ledger = payload.get("accounting_ledger")
        if isinstance(saved_ledger, list):
            ACCOUNTING_LEDGER[:] = saved_ledger[-10000:]
        saved_movements = payload.get("accounting_movements")
        if isinstance(saved_movements, list):
            ACCOUNTING_MOVEMENTS[:] = saved_movements[-20000:]
        _load_tax_archives_into_ledger()
        _load_movement_archives()
        # Backfill legacy rows once per month instead of rewriting the month for every row.
        _backfill_monthly_tax_archives()
        saved_log_24h = payload.get("log_entries_24h")
        if isinstance(saved_log_24h, list):
            SYSTEM_LOG_24H_ENTRIES[:] = saved_log_24h[:2000]
        saved_log_2h = payload.get("log_entries")
        if isinstance(saved_log_2h, list):
            SYSTEM_LOG_ENTRIES[:] = saved_log_2h[:500]
        saved_logs_txt = payload.get("logs")
        if isinstance(saved_logs_txt, list):
            SYSTEM_LOGS[:] = saved_logs_txt[:200]
        if not SYSTEM_LOGS and SYSTEM_LOG_ENTRIES:
            SYSTEM_LOGS[:] = [e.get("line", "") for e in SYSTEM_LOG_ENTRIES[:200] if e.get("line")]
        if not SYSTEM_LOG_24H_ENTRIES and SYSTEM_LOG_ENTRIES:
            SYSTEM_LOG_24H_ENTRIES[:] = list(SYSTEM_LOG_ENTRIES)
        _prune_old_logs()
        # Persisted values from earlier builds must not override the 8.12 profile.
        apply_812_strategy_defaults()
    except Exception as exc:
        print(f"[APEX CRITICAL] Obnova stavu zlyhala: {type(exc).__name__}: {exc}", flush=True)
        raise


def log_event(msg: str, persist: bool = False):
    global _STATE_DIRTY
    now_ts = time.time()
    now_dt = get_sk_now()
    ts = now_dt.strftime("%H:%M:%S")
    full_dt = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    cat, sym = _detect_log_category_and_symbol(msg)
    entry_obj = {
        "ts": now_ts,
        "datetime": full_dt,
        "time": ts,
        "category": cat,
        "symbol": sym,
        "message": msg,
        "line": line,
    }
    SYSTEM_LOG_ENTRIES.insert(0, entry_obj)
    if len(SYSTEM_LOG_ENTRIES) > 500:
        del SYSTEM_LOG_ENTRIES[500:]
    SYSTEM_LOG_24H_ENTRIES.insert(0, entry_obj)
    if len(SYSTEM_LOG_24H_ENTRIES) > 2000:
        del SYSTEM_LOG_24H_ENTRIES[2000:]
    _prune_old_logs(now_ts)
    print(line, flush=True)
    if persist:
        if now_ts - _LAST_PERSIST_TS >= PERSIST_MIN_INTERVAL_SEC:
            save_persistent_data()
        else:
            _STATE_DIRTY = True


def log_block_throttled(symbol: str, reason: str, cooldown_sec: float = 180.0):
    key = f"{symbol}:{reason}"
    now_ts = time.time()
    last_ts = LAST_BLOCK_LOG_TS.get(key, 0.0)
    if now_ts - last_ts >= cooldown_sec:
        LAST_BLOCK_LOG_TS[key] = now_ts
        log_event(f"Signal {symbol} [{CURRENT_TIMEFRAME}] pozastaveny: {reason}")


def send_telegram_msg(text: str, reply_markup: dict | None = None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    def _post(msg: str, parse_mode: str | None):
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": msg,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass

    try:
        _post(text, "HTML")
    except urllib.error.HTTPError as exc:
        # 400 býva po neplatnom HTML v texte: pošli správu znova bez formátovania.
        if exc.code == 400:
            try:
                _post(re.sub(r"</?[a-zA-Z][^>]*>", "", text), None)
                return
            except Exception as exc2:
                print(f"[APEX] Telegram (plain) zlyhal: {type(exc2).__name__}", flush=True)
                return
        print(f"[APEX] Telegram zlyhal: HTTP {exc.code}", flush=True)
    except Exception as exc:
        print(f"[APEX] Telegram zlyhal: {type(exc).__name__}", flush=True)


def telegram_answer_callback(callback_id: str, text: str = ""):
    """Potvrdí kliknutie na tlačidlo, aby v Telegrame neostalo točiť."""
    if not TELEGRAM_BOT_TOKEN or not callback_id:
        return
    try:
        data = urllib.parse.urlencode({"callback_query_id": callback_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery", data=data, method="POST"
        )
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception as exc:
        print(f"[APEX] answerCallbackQuery zlyhal: {type(exc).__name__}", flush=True)


# ==============================================================================
# OKX API KOMUNIKACIA (VEREJNE LIVE TRHOVE DATA + SUKROMNY DEMO UCET)
# ==============================================================================

def _http_get_json_sync(url: str, headers: dict | None = None) -> dict:
    try:
        req_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
        }
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:200]
        except Exception:
            pass
        return {"code": str(e.code), "msg": f"HTTP {e.code} {e.reason}: {err_body}", "data": []}
    except Exception as e:
        return {"code": "-1", "msg": str(e), "data": []}


_CUSTOM_BAR_AGGREGATION = {
    "3m": ("1m", 3),
    "8m": ("1m", 8),
    "10m": ("5m", 2),
    "20m": ("5m", 4),
}


def _aggregate_okx_candles(raw_candles: list, factor: int) -> list:
    if not raw_candles or factor <= 1:
        return raw_candles
    asc = list(reversed(raw_candles))
    interval_ms = factor * 60 * 1000
    buckets: dict[int, list] = {}
    for c in asc:
        ts_ms = int(safe_float(c[0], 0.0))
        if ts_ms <= 0:
            continue
        bucket_ts = (ts_ms // interval_ms) * interval_ms
        buckets.setdefault(bucket_ts, []).append(c)

    grouped = []
    for bucket_ts in sorted(buckets.keys()):
        chunk = buckets[bucket_ts]
        first_c = chunk[0]
        last_c = chunk[-1]
        o_val = safe_float(first_c[1])
        h_val = max(safe_float(c[2]) for c in chunk)
        l_val = min(safe_float(c[3]) for c in chunk)
        c_val = safe_float(last_c[4])
        v_val = sum(safe_float(c[5]) for c in chunk)
        vol_ccy_val = sum(safe_float(c[6]) if len(c) > 6 else 0.0 for c in chunk)
        vol_ccy_quote_val = sum(safe_float(c[7]) if len(c) > 7 else 0.0 for c in chunk)
        is_full_bucket = len(chunk) == factor and (str(last_c[8]) == "1" if len(last_c) > 8 else True)
        confirm_val = "1" if is_full_bucket else "0"
        grouped.append([
            str(bucket_ts),
            f"{o_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{h_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{l_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{c_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{v_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{vol_ccy_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{vol_ccy_quote_val:.8f}".rstrip("0").rstrip(".") or "0",
            confirm_val,
        ])
    return list(reversed(grouped))


def okx_public_request_sync(path_and_query: str) -> dict:
    parsed_url = urllib.parse.urlparse(path_and_query)
    qs = urllib.parse.parse_qs(parsed_url.query)
    bar_val = (qs.get("bar", [""])[0] or "").lower().strip()

    if bar_val not in _CUSTOM_BAR_AGGREGATION:
        for base in [OKX_PUBLIC_URL, "https://www.okx.com", "https://aws.okx.com"]:
            base_clean = base.strip().rstrip("/")
            if not base_clean:
                continue
            res = _http_get_json_sync(f"{base_clean}{path_and_query}")
            if res.get("code") == "0" and res.get("data"):
                return res

    if bar_val in _CUSTOM_BAR_AGGREGATION and parsed_url.path.endswith("/api/v5/market/candles"):
        src_bar, factor = _CUSTOM_BAR_AGGREGATION[bar_val]
        orig_limit = int(qs.get("limit", ["300"])[0] or "300")
        need_limit = min(300, max(240, orig_limit * factor + factor))
        new_q = dict(qs)
        new_q["bar"] = [src_bar]
        new_q["limit"] = [str(need_limit)]
        flat_pairs = [(k, v_item) for k, v_list in new_q.items() for v_item in v_list]
        fallback_path = f"{parsed_url.path}?{urllib.parse.urlencode(flat_pairs)}"
        for base in [OKX_PUBLIC_URL, "https://www.okx.com", "https://aws.okx.com"]:
            base_clean = base.strip().rstrip("/")
            if not base_clean:
                continue
            fb_res = _http_get_json_sync(f"{base_clean}{fallback_path}")
            if fb_res.get("code") == "0" and fb_res.get("data"):
                agg_data = _aggregate_okx_candles(fb_res["data"], factor)
                if agg_data:
                    return {"code": "0", "msg": "", "data": agg_data[:orig_limit]}

    return _http_get_json_sync(f"{OKX_PUBLIC_URL}{path_and_query}")


async def okx_public_request(path_and_query: str) -> dict:
    return await asyncio.to_thread(okx_public_request_sync, path_and_query)


def _build_okx_auth_headers(method: str, request_path: str, body: str = "") -> dict:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    prehash = f"{ts}{method.upper()}{request_path}{body}"
    sig = hmac.new(
        OKX_SECRET.encode("utf-8"),
        prehash.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    sign_b64 = base64.b64encode(sig).decode("utf-8")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "OK-ACCESS-KEY": OKX_API_KEY,
        "OK-ACCESS-SIGN": sign_b64,
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": OKX_PASSPHRASE,
    }
    if OKX_SIMULATED == "1":
        headers["x-simulated-trading"] = "1"
    return headers


_LAST_503_FALLBACK_LOG_TS = 0.0


def _okx_single_base_request_sync(base_url: str, method: str, request_path: str, body: str = "") -> dict:
    target_base = base_url.strip().rstrip("/")
    data_bytes = body.encode("utf-8") if body else None
    headers = _build_okx_auth_headers(method, request_path, body)
    try:
        req = urllib.request.Request(f"{target_base}{request_path}", data=data_bytes, headers=headers, method=method.upper())
        with urllib.request.urlopen(req, timeout=10) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            if parsed.get("code") == "0":
                return parsed
            return {
                "code": str(parsed.get("code", "-1")),
                "msg": f"[{target_base}] {parsed.get('msg', 'Neznama chyba OKX')} (code={parsed.get('code')})",
                "data": parsed.get("data", []),
            }
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:200]
        except Exception:
            pass
        return {"code": str(e.code), "msg": f"[{target_base}] HTTP {e.code} {e.reason}: {err_body}", "data": []}
    except Exception as e:
        return {"code": "-1", "msg": f"[{target_base}] {e}", "data": []}


def okx_request_sync(method: str, request_path: str, body: str = "") -> dict:
    global _LAST_503_FALLBACK_LOG_TS
    if not OKX_API_KEY or not OKX_SECRET or not OKX_PASSPHRASE:
        return {"code": "-1", "msg": "Chybaju OKX API kluce", "data": []}

    # Súkromné požiadavky nikdy nepresmerúvaj medzi DEMO/LIVE hostiteľmi.
    # Verejné trhové dáta majú samostatný OKX_PUBLIC_URL a týmto sa nemenia.
    primary_base = OKX_PRIVATE_BASE_URL
    return _okx_single_base_request_sync(primary_base, method, request_path, body)


async def okx_request(method: str, request_path: str, body: str = "") -> dict:
    return await asyncio.to_thread(okx_request_sync, method, request_path, body)


def okx_order_ack_accepted(response: dict) -> bool:
    """OKX code=0 is not enough: each data item has its own sCode/sMsg."""
    if not isinstance(response, dict) or str(response.get("code")) != "0":
        return False
    data = response.get("data")
    if not isinstance(data, list) or not data:
        return False
    return all(str(item.get("sCode", "0")) == "0" for item in data if isinstance(item, dict)) and all(
        isinstance(item, dict) for item in data
    )


def make_client_order_id(side: str) -> str:
    """OKX clOrdId: jedinečné ID s APEXB/APEXS prefixom, max. 32 znakov."""
    prefix = "APEXB" if str(side).lower() == "buy" else "APEXS"
    return prefix + uuid.uuid4().hex[:20].upper()


def _okx_fill_time_utc(fill_time_ms: str | int | None) -> str:
    try:
        ms = int(str(fill_time_ms))
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return ""


async def fetch_order_execution_details(inst_id: str, ord_id: str, retries: int = 8) -> dict:
    """Načíta order/fill snapshot podľa ordId. Stav partially_filled NIE JE terminálny.

    Volajúci, ktorý potrebuje definitívny výsledok, musí overiť state cez
    wait_for_order_terminal() alebo vlastnú kontrolu terminálneho stavu.
    """
    if not inst_id or not ord_id:
        return {"code": "-1", "msg": "Chýba instId alebo ordId", "data": []}
    path = "/api/v5/trade/order?" + urllib.parse.urlencode({"instId": inst_id, "ordId": ord_id})
    last_res = {"code": "-1", "msg": "Exekúcia zatiaľ nie je dostupná", "data": []}
    for attempt in range(max(1, retries)):
        last_res = await okx_request("GET", path)
        if last_res.get("code") == "0" and last_res.get("data"):
            detail = last_res["data"][0]
            filled = safe_float(detail.get("accFillSz"), 0.0)
            state = str(detail.get("state", "")).lower()
            if filled > 0 and (detail.get("fillTime") or state in {"filled", "partially_filled"}):
                return {"code": "0", "msg": "", "data": [detail]}
        if attempt + 1 < retries:
            await asyncio.sleep(0.5)
    return last_res


async def fetch_order_by_client_id(inst_id: str, client_order_id: str, retries: int = 4) -> dict:
    """Recover an order after a timeout/uncertain POST using its unique clOrdId."""
    if not inst_id or not client_order_id:
        return {"code": "-1", "msg": "Chýba instId alebo clOrdId", "data": []}
    path = "/api/v5/trade/order?" + urllib.parse.urlencode({"instId": inst_id, "clOrdId": client_order_id})
    last_res = {"code": "-1", "msg": "Objednávka podľa clOrdId zatiaľ nebola nájdená", "data": []}
    for attempt in range(max(1, retries)):
        last_res = await okx_request("GET", path)
        if last_res.get("code") == "0" and last_res.get("data"):
            return last_res
        if attempt + 1 < retries:
            await asyncio.sleep(0.5)
    return last_res


async def wait_for_order_terminal(inst_id: str, ord_id: str, max_wait_sec: float = 5.0) -> tuple[dict | None, bool]:
    """Wait for a single order to finish; cancel only its unfilled remainder.

    Returns (order_detail, terminal_confirmed). Never permits a replacement order
    while the original order can still execute.
    """
    if not inst_id or not ord_id:
        return None, False
    deadline = time.time() + max(0.5, max_wait_sec)
    last_detail = None
    terminal_states = {"filled", "canceled", "mmp_canceled"}
    while time.time() < deadline:
        res = await fetch_order_execution_details(inst_id, ord_id, retries=1)
        if res.get("code") == "0" and res.get("data"):
            last_detail = res["data"][0]
            state = str(last_detail.get("state") or "").lower()
            if state in terminal_states:
                return last_detail, True
        await asyncio.sleep(0.35)

    # The order is still live/partially filled: cancel only the remainder of this ordId.
    cancel_body = json.dumps({"instId": inst_id, "ordId": ord_id})
    cancel_res = await okx_request("POST", "/api/v5/trade/cancel-order", cancel_body)
    if cancel_res.get("code") != "0":
        return last_detail, False

    for _ in range(12):
        res = await fetch_order_execution_details(inst_id, ord_id, retries=1)
        if res.get("code") == "0" and res.get("data"):
            last_detail = res["data"][0]
            state = str(last_detail.get("state") or "").lower()
            if state in terminal_states:
                return last_detail, True
        await asyncio.sleep(0.4)
    return last_detail, False


def normalize_order_execution(detail: dict, side: str, inst_id: str) -> dict:
    base_ccy, quote_ccy = (inst_id.split("-", 1) + [""])[:2]
    filled_qty = safe_float(detail.get("accFillSz"), 0.0)
    avg_px = safe_float(detail.get("avgPx"), 0.0)
    fee_raw = safe_float(detail.get("fee"), 0.0)
    fee_ccy = str(detail.get("feeCcy") or "")
    fee_abs = abs(fee_raw)
    base_fee = fee_abs if fee_ccy.upper() == base_ccy.upper() else 0.0
    quote_fee = fee_abs if fee_ccy.upper() == quote_ccy.upper() else (fee_abs * avg_px if base_fee else 0.0)
    if str(side).lower() == "buy":
        net_base_qty = max(0.0, filled_qty - base_fee)
        quote_cost = filled_qty * avg_px + quote_fee
    else:
        net_base_qty = filled_qty + base_fee
        quote_cost = filled_qty * avg_px - quote_fee
    fill_ms = str(detail.get("fillTime") or "")
    return {
        "accFillSz": filled_qty,
        "avgPx": avg_px,
        "fee": fee_raw,
        "feeCcy": fee_ccy,
        "fillTime": fill_ms,
        "fill_time_utc": _okx_fill_time_utc(fill_ms),
        "net_base_qty": net_base_qty,
        "quote_fee": quote_fee,
        "gross_quote_value": filled_qty * avg_px,
        "quote_value": quote_cost,
        "ordId": str(detail.get("ordId") or ""),
        "clOrdId": str(detail.get("clOrdId") or ""),
        "state": str(detail.get("state") or ""),
    }


def _okx_fill_to_accounting_row(fill: dict, source: str = "", reason: str = "", client_order_id_override: str = "") -> dict:
    symbol = str(fill.get("instId") or "")
    side = str(fill.get("side") or "").upper()
    base_ccy, quote_ccy = (symbol.split("-", 1) + [""])[:2]
    qty = safe_float(fill.get("fillSz"), 0.0)
    price = safe_float(fill.get("fillPx"), 0.0)
    fee = safe_float(fill.get("fee"), 0.0)  # OKX: negative=fee charged, positive=rebate.
    fee_ccy = str(fill.get("feeCcy") or "")
    gross_quote = qty * price
    signed_fee_cost_quote = 0.0
    if fee_ccy.upper() == quote_ccy.upper():
        signed_fee_cost_quote = -fee
    elif fee_ccy.upper() == base_ccy.upper():
        signed_fee_cost_quote = -fee * price
    if side == "BUY":
        net_base_qty = qty + fee if fee_ccy.upper() == base_ccy.upper() else qty
        quote_value = gross_quote + signed_fee_cost_quote
    else:
        net_base_qty = qty - fee if fee_ccy.upper() == base_ccy.upper() else qty
        quote_value = gross_quote - signed_fee_cost_quote
    fill_ms = str(fill.get("fillTime") or "")
    cl_ord_id = str(fill.get("clOrdId") or client_order_id_override or "")
    detected_source = ("APEX_AUTO" if cl_ord_id.startswith(("APEXB", "APEXS")) else "MANUAL_OKX")
    final_source = detected_source
    return {
        "side": side,
        "symbol": symbol,
        "OKX_Order_ID": str(fill.get("ordId") or ""),
        "OKX_Trade_ID": str(fill.get("tradeId") or ""),
        "OKX_Bill_ID": str(fill.get("billId") or ""),
        "Client_Order_ID": cl_ord_id,
        "UTC_Time": _okx_fill_time_utc(fill_ms),
        "fillTime": fill_ms,
        "ts": str(fill.get("ts") or ""),
        "quantity": qty,
        "net_base_qty": max(0.0, net_base_qty),
        "price": price,
        "gross_quote_value": gross_quote,
        "fee": fee,
        "fee_ccy": fee_ccy,
        "quote_fee": signed_fee_cost_quote,
        "quote_value": quote_value,
        "exec_type": str(fill.get("execType") or ""),
        "fee_rate": str(fill.get("feeRate") or ""),
        "trade_quote_ccy": str(fill.get("tradeQuoteCcy") or quote_ccy),
        "sub_type": str(fill.get("subType") or ""),
        "source": final_source,
        "reason": reason,
        "account_mode": OKX_ACCOUNT_MODE,
        "accounting_status": "CONFIRMED_OKX_FILL",
        "fee_valuation_status": "QUOTE_VALUED" if fee_ccy.upper() in {base_ccy.upper(), quote_ccy.upper()} else "RAW_FEE_CURRENCY_PRESERVED",
    }


def _remove_legacy_order_summary_rows(ord_id: str):
    """Remove an older order-level summary once exact individual fills are available."""
    if not ord_id:
        return
    ACCOUNTING_LEDGER[:] = [
        row for row in ACCOUNTING_LEDGER
        if not (str(row.get("OKX_Order_ID", "")) == ord_id and not row.get("OKX_Trade_ID"))
    ]
    try:
        for name in os.listdir(TAX_ARCHIVE_DIR):
            if not (name.startswith("APEX_OKX_") and name.endswith(".json")):
                continue
            json_path = os.path.join(TAX_ARCHIVE_DIR, name)
            with open(json_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict) or not isinstance(payload.get("trades"), list):
                continue
            before = len(payload["trades"])
            payload["trades"] = [
                row for row in payload["trades"]
                if not (str(row.get("OKX_Order_ID", "")) == ord_id and not row.get("OKX_Trade_ID"))
            ]
            if len(payload["trades"]) != before:
                payload["trade_count"] = len(payload["trades"])
                _atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2))
                month = str(payload.get("month_utc") or name[len("APEX_OKX_"):-len(".json")])
                csv_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_{month}.csv")
                _atomic_write_text(csv_path, _build_tax_csv_content(payload["trades"]))
    except Exception as exc:
        log_event(f"Upozornenie pri nahradení starej súhrnnej evidencie ordId={ord_id}: {exc}")


def append_accounting_fills(
    fills: list[dict], source: str = "", reason: str = "",
    client_order_id_override: str = "", replace_legacy_summaries: bool = False,
) -> int:
    """Store individual OKX executions and persist each affected month once."""
    if not fills:
        return 0
    if replace_legacy_summaries:
        ord_ids = {str(x.get("ordId") or "") for x in fills if x.get("ordId")}
        for ord_id in ord_ids:
            _remove_legacy_order_summary_rows(ord_id)
    existing = {_accounting_row_key(x) for x in ACCOUNTING_LEDGER if isinstance(x, dict)}
    added_rows = []
    for fill in sorted(fills, key=lambda x: (str(x.get("fillTime", "")), str(x.get("tradeId", "")))):
        row = _okx_fill_to_accounting_row(fill, source=source, reason=reason, client_order_id_override=client_order_id_override)
        if not row["OKX_Trade_ID"] or not row["OKX_Order_ID"] or row["quantity"] <= 0 or row["price"] <= 0:
            continue
        key = _accounting_row_key(row)
        if key in existing:
            continue
        ACCOUNTING_LEDGER.append(row)
        existing.add(key)
        added_rows.append(row)
    if len(ACCOUNTING_LEDGER) > 10000:
        del ACCOUNTING_LEDGER[:-10000]
    if added_rows:
        try:
            _write_monthly_tax_archive_batch(added_rows)
        except Exception as exc:
            log_event(f"CHYBA ULOŽENIA MESAČNÉHO DAŇOVÉHO ARCHÍVU: {exc}", persist=True)
    return len(added_rows)


async def fetch_order_fills_history(inst_id: str, ord_id: str, retries: int = 5) -> list[dict]:
    """Fetch every individual SPOT fill for one order; return [] if pagination is incomplete."""
    if not inst_id or not ord_id:
        return []
    all_fills: list[dict] = []
    after = ""
    for page in range(1000):
        params = {"instType": "SPOT", "instId": inst_id, "ordId": ord_id, "limit": "100"}
        if after:
            params["after"] = after
        path = "/api/v5/trade/fills-history?" + urllib.parse.urlencode(params)
        response = {"code": "-1", "msg": "", "data": []}
        for attempt in range(max(1, retries)):
            response = await okx_request("GET", path)
            if response.get("code") == "0":
                break
            if attempt + 1 < retries:
                await asyncio.sleep(0.4)
        if response.get("code") != "0":
            log_event(f"OKX fills-history chyba pre {inst_id} ordId={ord_id}: {response.get('msg')}; opakovaná synchronizácia doplní záznamy.", persist=True)
            return []
        data = response.get("data") or []
        all_fills.extend(x for x in data if str(x.get("ordId") or "") == ord_id)
        if len(data) < 100:
            break
        next_after = str(data[-1].get("billId") or "")
        if not next_after or next_after == after:
            return []
        after = next_after
        await asyncio.sleep(0.22)
    else:
        log_event(f"OKX fills-history pre {inst_id} ordId={ord_id} prekročila bezpečný limit stránkovania; záznam sa zatiaľ neuzavrel.", persist=True)
        return []
    unique = {}
    for fill in all_fills:
        trade_id = str(fill.get("tradeId") or "")
        if trade_id:
            unique[trade_id] = fill
    return list(unique.values())


async def sync_recent_apex_fills(days_back: int = 90) -> int:
    """Reconcile ALL account SPOT fills (APEX and manual) from OKX, with complete paging."""
    if not (OKX_API_KEY and OKX_SECRET and OKX_PASSPHRASE):
        return 0
    sync_from_ms = int((time.time() - max(1, days_back) * 86400) * 1000)
    if FRESH_DEMO_START_MS > 0:
        sync_from_ms = max(sync_from_ms, FRESH_DEMO_START_MS)
    begin_ms = str(sync_from_ms)
    after = ""
    all_rows: list[dict] = []
    complete = False
    for page in range(1000):
        params = {"instType": "SPOT", "begin": begin_ms, "limit": "100"}
        if after:
            params["after"] = after
        response = await okx_request("GET", "/api/v5/trade/fills-history?" + urllib.parse.urlencode(params))
        if response.get("code") != "0":
            log_event(f"OKX kompletná synchronizácia SPOT fillov zlyhala: {response.get('msg')}; ďalší cyklus ju zopakuje.", persist=True)
            return -1
        rows = response.get("data") or []
        all_rows.extend(row for row in rows if str(row.get("instType") or "SPOT").upper() == "SPOT")
        if len(rows) < 100:
            complete = True
            break
        next_after = str(rows[-1].get("billId") or "")
        if not next_after or next_after == after:
            log_event("OKX SPOT fills: stránkovanie sa nedokončilo; tento cyklus sa nezapíše.", persist=True)
            return -1
        after = next_after
        await asyncio.sleep(0.22)
    if not complete:
        log_event("OKX SPOT fills: prekročený bezpečný limit stránkovania; tento cyklus sa nezapíše.", persist=True)
        return -1
    added_total = append_accounting_fills(all_rows, source="OKX_RECONCILIATION", replace_legacy_summaries=False) if all_rows else 0
    if all_rows:
        save_persistent_data()
    if added_total:
        log_event(f"OKX účtovníctvo: doplnených {added_total} SPOT fillov (APEX aj ručné obchody).", persist=True)
    return added_total

def _historical_archive_state_path() -> str:
    return os.path.join(TAX_ARCHIVE_DIR, "APEX_OKX_HISTORICAL_SYNC_STATE.json")


def _load_historical_archive_state() -> dict:
    path = _historical_archive_state_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {"requested_quarter": "", "requested_at": 0, "completed": [], "last_request_at": 0}
    except Exception as exc:
        log_event(f"OKX historický archív: stav sa nedá načítať ({exc}).", persist=True)
        return {"requested_quarter": "", "requested_at": 0, "completed": [], "last_request_at": 0}


def _save_historical_archive_state(state: dict):
    _atomic_write_text(_historical_archive_state_path(), json.dumps(state, ensure_ascii=False, indent=2))


def _historical_quarters_until_now() -> list[str]:
    now = datetime.now(timezone.utc)
    last_completed_quarter = (now.month - 1) // 3
    if last_completed_quarter == 0:
        year, quarter = now.year - 1, 4
    else:
        year, quarter = now.year, last_completed_quarter
    result = []
    for year_value in range(2021, year + 1):
        for q in range(1, 5):
            if (year_value, q) > (year, quarter):
                break
            if year_value == 2021 and q == 1:
                # OKX archive begins on 1 February 2021; Q1 is still requested.
                pass
            result.append(f"{year_value}-Q{q}")
    return result


def _decode_okx_archive_payload(raw: bytes) -> str:
    """OKX may return a plain CSV, ZIP, or gzip-compressed CSV."""
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if not names:
                raise ValueError("OKX archív ZIP neobsahuje CSV súbor")
            raw = zf.read(names[0])
    elif raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8-sig", errors="replace")


def _persist_historical_bill_rows(quarter: str, rows: list[dict]) -> int:
    """Keep every OKX bill row verbatim; only promote rows with proven fill fields."""
    year, q = quarter.split("-Q", 1)
    json_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_BILLS_{year}_Q{q}.json")
    csv_path = os.path.join(TAX_ARCHIVE_DIR, f"APEX_OKX_BILLS_{year}_Q{q}.csv")
    # Replace atomically with the complete quarterly source export (not append-only).
    payload = {
        "archive": "OKX account bills history archive (raw source)",
        "quarter": quarter,
        "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "row_count": len(rows),
        "rows": rows,
    }
    _atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2))
    if rows:
        out = io.StringIO(newline="")
        fields = list(dict.fromkeys(k for row in rows for k in row.keys()))
        writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        _atomic_write_text(csv_path, "\ufeff" + out.getvalue())
    else:
        _atomic_write_text(csv_path, "\ufeff")

    # The archive CSV is a bill ledger, not guaranteed to expose a side for every
    # subtype. Never invent BUY/SELL: only promote rows where side is explicit.
    fills = []
    for item in rows:
        if str(item.get("instType", "")).upper() != "SPOT":
            continue
        side = str(item.get("side", "")).lower()
        if side not in {"buy", "sell"}:
            continue
        if not (item.get("tradeId") and item.get("ordId") and item.get("fillSz") and item.get("fillPx")):
            continue
        fill = dict(item)
        fill.setdefault("feeCcy", item.get("feeCcy") or item.get("ccy", ""))
        fill.setdefault("fillTime", item.get("fillTime") or item.get("ts", ""))
        fill.setdefault("billId", item.get("billId", ""))
        fills.append(fill)
    if fills:
        append_accounting_fills(fills, source="OKX_HISTORICAL_BILL_ARCHIVE")
    return len(rows)


async def sync_one_historical_bill_quarter() -> dict:
    """Advance one OKX quarterly archive job; OKX limits archive requests to 12/day."""
    if not (OKX_API_KEY and OKX_SECRET and OKX_PASSPHRASE):
        return {"status": "disabled", "reason": "missing_api_credentials"}
    state = _load_historical_archive_state()
    completed = set(str(x) for x in state.get("completed", []) if x)
    requested = str(state.get("requested_quarter") or "")
    now_ts = time.time()

    if requested:
        year, quarter = requested.split("-Q", 1)
        query = urllib.parse.urlencode({"year": year, "quarter": f"Q{quarter}"})
        response = await okx_request("GET", f"/api/v5/account/bills-history-archive?{query}")
        if response.get("code") != "0":
            log_event(f"OKX historický archív {requested}: kontrola zlyhala ({response.get('msg')}).", persist=True)
            return {"status": "error", "quarter": requested, "message": response.get("msg", "")}
        data = (response.get("data") or [{}])[0]
        if data.get("state") == "finished" and data.get("fileHref"):
            try:
                def _download_archive(url: str) -> bytes:
                    req = urllib.request.Request(url, headers={"User-Agent": "APEX-OKX-accounting/1.0"})
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        return resp.read()
                raw = await asyncio.to_thread(_download_archive, str(data["fileHref"]))
                csv_text = _decode_okx_archive_payload(raw)
                parsed = list(csv.DictReader(io.StringIO(csv_text)))
                row_count = _persist_historical_bill_rows(requested, parsed)
                completed.add(requested)
                state.update({"completed": sorted(completed), "requested_quarter": "", "requested_at": 0})
                _save_historical_archive_state(state)
                log_event(f"OKX historický archív {requested}: uložených {row_count} pôvodných bill záznamov.", persist=True)
                return {"status": "completed", "quarter": requested, "rows": row_count}
            except Exception as exc:
                log_event(f"OKX historický archív {requested}: stiahnutie/spracovanie zlyhalo ({exc}).", persist=True)
                return {"status": "error", "quarter": requested, "message": str(exc)}
        if data.get("state") == "failed":
            state["requested_quarter"] = ""
            state["requested_at"] = 0
            _save_historical_archive_state(state)
            return {"status": "failed", "quarter": requested}
        return {"status": "waiting", "quarter": requested, "okx_state": data.get("state", "ongoing")}

    # Respect OKX's 12 requests/day limit: at most one new quarter per 2 hours.
    if now_ts - safe_float(state.get("last_request_at"), 0.0) < 7200:
        return {"status": "throttled"}
    next_quarter = next((q for q in _historical_quarters_until_now() if q not in completed), "")
    if not next_quarter:
        state["all_historical_quarters_complete"] = True
        _save_historical_archive_state(state)
        return {"status": "complete", "quarters": len(completed)}
    year, quarter = next_quarter.split("-Q", 1)
    body = json.dumps({"year": year, "quarter": f"Q{quarter}"}, separators=(",", ":"))
    response = await okx_request("POST", "/api/v5/account/bills-history-archive", body)
    if response.get("code") != "0":
        # Back off even on unsupported-account/API errors; do not hammer OKX.
        state["last_request_at"] = now_ts
        _save_historical_archive_state(state)
        log_event(f"OKX historický archív {next_quarter}: požiadavka zlyhala ({response.get('msg')}).", persist=True)
        return {"status": "error", "quarter": next_quarter, "message": response.get("msg", "")}
    state.update({"requested_quarter": next_quarter, "requested_at": now_ts, "last_request_at": now_ts})
    _save_historical_archive_state(state)
    return {"status": "requested", "quarter": next_quarter}


async def accounting_reconciliation_loop():
    initial_sync_done = False
    while True:
        try:
            lookback = 90 if not initial_sync_done else 7
            result = await sync_recent_apex_fills(days_back=lookback)
            movement_result = await sync_recent_account_movements(days_back=lookback)
            if result >= 0 and movement_result >= 0:
                initial_sync_done = True
            # In a clean DEMO test run, do not import historical quarterly bills:
            # that would reintroduce records from before the agreed test start.
            if FRESH_DEMO_START_MS <= 0:
                await sync_one_historical_bill_quarter()
        except Exception as exc:
            log_event(f"Chyba pravidelnej OKX účtovnej synchronizácie: {exc}", persist=True)
        await asyncio.sleep(900)


def fetch_account_capital_sync(ccy: str = "USDC", force_refresh: bool = False) -> float:
    global LAST_BALANCE_ERROR_LOG_TS, ACTIVE_BALANCE_CCY, _BALANCE_429_BACKOFF_UNTIL
    preferred = str(ccy).upper()
    now_ts = time.time()
    cached = _BALANCE_CACHE.get(preferred)
    if not force_refresh and cached is not None and (now_ts - cached[0]) < BALANCE_CACHE_TTL_SEC:
        ACTIVE_BALANCE_CCY = cached[2]
        return cached[1]
    if not force_refresh and cached is not None and now_ts < _BALANCE_429_BACKOFF_UNTIL:
        ACTIVE_BALANCE_CCY = cached[2]
        return cached[1]
    try:
        res = okx_request_sync("GET", "/api/v5/account/balance")
        if res.get("code") == "0":
            balances_by_ccy: dict[str, float] = {}
            for acc in res.get("data", []):
                for item in acc.get("details", []):
                    item_ccy = str(item.get("ccy", "")).upper()
                    if not item_ccy:
                        continue
                    # availBal is the spendable amount. cashBal/eq can include
                    # funds locked in orders or valuation amounts and must not size BUYs.
                    available = max(0.0, safe_float(item.get("availBal"), 0.0))
                    if available > balances_by_ccy.get(item_ccy, 0.0):
                        balances_by_ccy[item_ccy] = available

            ACTIVE_BALANCE_CCY = preferred
            val = balances_by_ccy.get(preferred, 0.0)
            _BALANCE_CACHE[preferred] = (now_ts, val, ACTIVE_BALANCE_CCY)
            return val

        err_code = str(res.get("code", ""))
        err_msg = str(res.get("msg", ""))
        is_rate_or_busy = err_code in {"429", "503", "50013"} or any(k in err_msg for k in ["429", "503", "50013", "Too Many Requests", "System is busy"])
        if is_rate_or_busy:
            _BALANCE_429_BACKOFF_UNTIL = now_ts + 25.0
            if cached is not None:
                ACTIVE_BALANCE_CCY = cached[2]
                return cached[1]

        if now_ts - LAST_BALANCE_ERROR_LOG_TS >= 300:
            LAST_BALANCE_ERROR_LOG_TS = now_ts
            log_event(f"OKX zostatok chyba (code={res.get('code')}): {res.get('msg')}")
    except Exception as err:
        if now_ts - LAST_BALANCE_ERROR_LOG_TS >= 300:
            LAST_BALANCE_ERROR_LOG_TS = now_ts
            log_event(f"Chyba pri nacitani zostatku: {err}")
    return cached[1] if cached is not None else 0.0


async def fetch_account_capital(ccy: str = "USDC", force_refresh: bool = False) -> float:
    return await asyncio.to_thread(fetch_account_capital_sync, ccy, force_refresh)


def get_instrument_rules_sync(inst_id: str) -> tuple[float, float]:
    try:
        res = okx_public_request_sync(f"/api/v5/public/instruments?instType=SPOT&instId={inst_id}")
        if res.get("code") == "0" and res.get("data"):
            d = res["data"][0]
            lot_sz = safe_float(d.get("lotSz"), 0.01)
            min_sz = safe_float(d.get("minSz"), 0.01)
            tick_sz = safe_float(d.get("tickSz"), 0.0)
            if tick_sz > 0:
                _INSTRUMENT_TICK_CACHE[inst_id] = tick_sz
            return max(1e-8, lot_sz), max(1e-8, min_sz)
    except Exception as exc:
        print(f"[APEX] get_instrument_rules {inst_id}: {type(exc).__name__}: {exc}", flush=True)
    print(f"[APEX] Pravidlá nástroja {inst_id} sa nepodarilo načítať, používam predvolené 0.01/0.01.", flush=True)
    return 0.01, 0.01


async def get_instrument_rules(inst_id: str) -> tuple[float, float]:
    return await asyncio.to_thread(get_instrument_rules_sync, inst_id)


def format_amount(raw_amount: float, lot_sz: float, min_sz: float) -> str | None:
    if raw_amount < min_sz or lot_sz <= 0:
        return None
    steps = math.floor(raw_amount / lot_sz)
    amt = steps * lot_sz
    if amt < min_sz:
        return None
    lot_str = f"{lot_sz:.10f}".rstrip("0").rstrip(".")
    decimals = len(lot_str.split(".")[1]) if "." in lot_str else 0
    return f"{amt:.{decimals}f}"


def calc_simulated_fee_metrics(invested_quote: float, exit_value_quote: float) -> tuple[float, float, float]:
    """Estimate entry/exit fees in the trading pair's quote currency."""
    if not SETTINGS.get("simulate_fees", True):
        return 0.0, 0.0, 0.0
    fee_rate = max(0.0, safe_float(SETTINGS.get("taker_fee_pct"), 0.10)) / 100.0
    entry_fee = invested_quote * fee_rate
    exit_fee = exit_value_quote * fee_rate
    return round(entry_fee, 4), round(exit_fee, 4), round(entry_fee + exit_fee, 4)


def record_closed_trade(
    symbol: str,
    pnl_pct: float,
    pnl_quote: float,
    reason: str,
    gross_pnl_pct: float | None = None,
    gross_pnl_quote: float | None = None,
    fee_quote: float = 0.0,
    persist: bool = False,
    quote_ccy: str = "USDC",
    excluded_from_stats: bool = False,
):
    quote = str(quote_ccy or "USDC").upper()
    pnl_quote = safe_float(pnl_quote, 0.0)
    gross_quote = pnl_quote if gross_pnl_quote is None else safe_float(gross_pnl_quote, 0.0)
    fee_quote = safe_float(fee_quote, 0.0)
    is_usdc = quote == "USDC"
    result_badge = "🟩" if pnl_quote >= 0 else "🟥"
    trade_rec = {
        "time": get_sk_time_str(),
        "symbol": symbol,
        "result_badge": result_badge,
        "pnl_pct": round(pnl_pct, 2),
        "gross_pnl_pct": round(pnl_pct if gross_pnl_pct is None else gross_pnl_pct, 2),
        "quote_ccy": quote,
        "pnl_quote": round(pnl_quote, 8),
        "gross_pnl_quote": round(gross_quote, 8),
        "fee_quote": round(fee_quote, 8),
        # Legacy dashboard/statistics fields are meaningful only for USDC trades.
        "pnl_usdc": round(pnl_quote, 8) if is_usdc else 0.0,
        "gross_pnl_usdc": round(gross_quote, 8) if is_usdc else 0.0,
        "fee_usdc": round(fee_quote, 8) if is_usdc else 0.0,
        "reason": reason,
        "excluded_from_stats": bool(excluded_from_stats),
    }
    CLOSED_TRADES_HISTORY.insert(0, trade_rec)
    if len(CLOSED_TRADES_HISTORY) > 200:
        del CLOSED_TRADES_HISTORY[200:]
    if persist:
        save_persistent_data()


def calculate_stats() -> dict:
    # Never add unlike quote currencies together. Legacy records without quote_ccy are USDC.
    usdc_trades = [t for t in CLOSED_TRADES_HISTORY if str(t.get("quote_ccy") or "USDC").upper() == "USDC"]
    # Zlomkové (okamžite zrušené) obchody nevstupujú do počtu/win rate, ale ich PnL a poplatky áno.
    counted_trades = [t for t in usdc_trades if not t.get("excluded_from_stats")]
    total = len(counted_trades)
    wins = sum(1 for t in counted_trades if safe_float(t.get("pnl_quote", t.get("pnl_usdc"))) > 0)
    losses = total - wins
    total_pnl = sum(safe_float(t.get("pnl_quote", t.get("pnl_usdc"))) for t in usdc_trades)
    gross_pnl = sum(safe_float(t.get("gross_pnl_quote", t.get("gross_pnl_usdc", t.get("pnl_usdc")))) for t in usdc_trades)
    total_fees = sum(safe_float(t.get("fee_quote", t.get("fee_usdc")), 0.0) for t in usdc_trades)
    win_rate = (wins / total * 100.0) if total else 0.0
    return {
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "total_pnl": round(total_pnl, 2),
        "gross_pnl": round(gross_pnl, 2),
        "total_fees": round(total_fees, 2),
        "win_rate": round(win_rate, 1),
        "stats_quote_ccy": "USDC",
        "non_usdc_trades": len(CLOSED_TRADES_HISTORY) - len(usdc_trades),
        "all_quote_trades": len(CLOSED_TRADES_HISTORY),
    }


def update_top_liquid_symbols_sync():
    global TOP_LIQUID_SYMBOLS
    try:
        res = okx_public_request_sync("/api/v5/market/tickers?instType=SPOT")
        if res.get("code") != "0" or not res.get("data"):
            return
        candidates = []
        for t in res["data"]:
            inst = t.get("instId", "")
            if inst.endswith("-USDC") and inst not in EXCLUDED_SYMBOLS:
                vol_ccy = safe_float(t.get("volCcy24h"), 0.0)
                if vol_ccy >= 500000.0:
                    candidates.append((vol_ccy, inst))
        candidates.sort(key=lambda x: x[0], reverse=True)
        top = [inst for _, inst in candidates[:20] if inst not in EXCLUDED_SYMBOLS]
        if len(top) >= 5:
            TOP_LIQUID_SYMBOLS = top
        else:
            TOP_LIQUID_SYMBOLS = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS]
    except Exception as e:
        log_event(f"Chyba pri aktualizacii top symbolov: {e}")


async def update_top_liquid_symbols():
    await asyncio.to_thread(update_top_liquid_symbols_sync)


# ==============================================================================
# HEIKIN-ASHI KONVERZIA & VYPOCET RSI (PRESNE WILDER / RMA AKO TV ta.rsi)
# ==============================================================================

def compute_heikin_ashi_candles_data(candles: list) -> list[dict]:
    ha_list: list[dict] = []
    prev_ha_open: float | None = None
    prev_ha_close: float | None = None

    for c in candles:
        o = safe_float(c[1], 0.0)
        h = safe_float(c[2], 0.0)
        l = safe_float(c[3], 0.0)
        cl = safe_float(c[4], 0.0)

        ha_close = (o + h + l + cl) / 4.0
        if prev_ha_open is None or prev_ha_close is None:
            ha_open = (o + cl) / 2.0
        else:
            ha_open = (prev_ha_open + prev_ha_close) / 2.0

        ha_high = max(h, ha_open, ha_close)
        ha_low = min(l, ha_open, ha_close)

        ha_list.append({
            "ts": str(c[0]),
            "open": ha_open,
            "high": ha_high,
            "low": ha_low,
            "close": ha_close,
        })
        prev_ha_open = ha_open
        prev_ha_close = ha_close

    return ha_list


def compute_heikin_ashi_closes(candles: list) -> list[float]:
    return [item["close"] for item in compute_heikin_ashi_candles_data(candles)]


def compute_candle_wick_sl_sync(
    okx_symbol: str,
    bar_tf: str,
    entry_price: float,
    lookback: int = 2,
    use_ha: bool = False,
    only_conf: bool = True,
) -> float | None:
    """Vypocita uroven SL zo spodneho knotu (low) poslednych N sviecok podla aktivneho rezimu (HA/NORM)."""
    n_back = max(1, min(3, int(lookback)))
    if entry_price <= 0:
        return None
    tf_norm = str(bar_tf or "15m").lower().strip()
    res = okx_public_request_sync(f"/api/v5/market/candles?instId={okx_symbol}&bar={tf_norm}&limit=50")
    if res.get("code") != "0" or not res.get("data"):
        return None

    candles = list(reversed(res["data"]))
    if only_conf:
        closed_candles = [c for c in candles[:-1] if len(c) <= 8 or str(c[8]) == "1"]
        if len(closed_candles) < n_back:
            closed_candles = candles[:-1]
    else:
        closed_candles = candles[:-1] if len(candles) > 1 else candles

    if not closed_candles:
        return None

    if use_ha:
        ha_rows = compute_heikin_ashi_candles_data(closed_candles)
        slice_rows = ha_rows[-n_back:]
        lows = [safe_float(r.get("low"), 0.0) for r in slice_rows if safe_float(r.get("low"), 0.0) > 0]
    else:
        slice_candles = closed_candles[-n_back:]
        lows = [safe_float(c[3], 0.0) for c in slice_candles if safe_float(c[3], 0.0) > 0]

    if not lows:
        return None

    lowest_wick = min(lows)
    if lowest_wick <= 0 or lowest_wick >= entry_price:
        return None
    return lowest_wick


async def compute_candle_wick_sl(
    okx_symbol: str,
    bar_tf: str,
    entry_price: float,
    lookback: int = 2,
    use_ha: bool = False,
    only_conf: bool = True,
) -> float | None:
    return await asyncio.to_thread(
        compute_candle_wick_sl_sync,
        okx_symbol,
        bar_tf,
        entry_price,
        lookback,
        use_ha,
        only_conf,
    )


def compute_tradingview_rsi_series(closes: list[float], length: int) -> list[float | None]:
    n = len(closes)
    rsi_vals: list[float | None] = [None] * n
    if n <= length or length < 2:
        return rsi_vals

    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        elif diff < 0:
            losses[i] = -diff

    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length

    if avg_loss == 0.0:
        rsi_vals[length] = 100.0 if avg_gain > 0 else 50.0
    else:
        rs = avg_gain / avg_loss
        rsi_vals[length] = 100.0 - (100.0 / (1.0 + rs))

    alpha = 1.0 / length
    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gains[i]) * alpha
        avg_loss = (avg_loss * (length - 1) + losses[i]) * alpha
        if avg_loss == 0.0:
            rsi_vals[i] = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi_vals[i] = 100.0 - (100.0 / (1.0 + rs))

    return rsi_vals


def smooth_rsi_series(rsi_vals: list[float | None], smooth_type: str = "EMA", smooth_len: int = 3) -> list[float | None]:
    n = len(rsi_vals)
    length = max(1, min(30, int(smooth_len)))
    if length <= 1 or n == 0:
        return list(rsi_vals)

    mode = str(smooth_type or "EMA").upper().strip()
    out: list[float | None] = [None] * n

    first_idx = next((i for i, v in enumerate(rsi_vals) if v is not None), None)
    if first_idx is None:
        return out

    if mode == "SMA":
        for i in range(first_idx + length - 1, n):
            window = [rsi_vals[j] for j in range(i - length + 1, i + 1) if rsi_vals[j] is not None]
            if len(window) == length:
                out[i] = sum(window) / length
        return out

    valid_slice = [(i, float(rsi_vals[i])) for i in range(first_idx, n) if rsi_vals[i] is not None]
    if mode == "EMA":
        alpha = 2.0 / (length + 1.0)
        acc = valid_slice[0][1]
        out[valid_slice[0][0]] = acc
        for idx, val in valid_slice[1:]:
            acc = alpha * val + (1.0 - alpha) * acc
            out[idx] = acc
        return out

    # Pine ta.rma uses an SMA seed followed by Wilder's recursive average.
    if len(valid_slice) < length:
        return out
    alpha = 1.0 / length
    init_idx, _ = valid_slice[length - 1]
    acc = sum(val for _, val in valid_slice[:length]) / length
    out[init_idx] = acc
    for idx, val in valid_slice[length:]:
        acc = alpha * val + (1.0 - alpha) * acc
        out[idx] = acc
    return out


def _get_effective_rsi_series(closes: list[float], length: int) -> list[float | None]:
    raw_series = compute_tradingview_rsi_series(closes, length)
    mode = str(SETTINGS.get("rsi_smooth_mode", "SMA" if SETTINGS.get("rsi_smooth_enabled", False) else "NONE")).upper().strip()
    if mode == "NONE":
        return raw_series
    if mode not in {"SMA", "EMA", "RMA"}:
        mode = "SMA"
    s_len = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
    return smooth_rsi_series(raw_series, smooth_type=mode, smooth_len=s_len)


def _wma_series(values: list[float], period: int) -> list[float | None]:
    period = max(1, int(period))
    out: list[float | None] = [None] * len(values)
    denominator = period * (period + 1) / 2.0
    for i in range(period - 1, len(values)):
        window = values[i - period + 1:i + 1]
        out[i] = sum((j + 1) * value for j, value in enumerate(window)) / denominator
    return out


def _sma_series(values: list[float], period: int) -> list[float | None]:
    period = max(1, int(period))
    out: list[float | None] = [None] * len(values)
    for i in range(period - 1, len(values)):
        out[i] = sum(values[i - period + 1:i + 1]) / period
    return out


def _ema_series(values: list[float], period: int) -> list[float | None]:
    period = max(1, int(period))
    out: list[float | None] = [None] * len(values)
    if not values:
        return out
    acc = values[0]
    out[0] = acc
    alpha = 2.0 / (period + 1.0)
    for i in range(1, len(values)):
        acc = alpha * values[i] + (1.0 - alpha) * acc
        out[i] = acc
    return out


def _rma_series(values: list[float], period: int) -> list[float | None]:
    period = max(1, int(period))
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    acc = sum(values[:period]) / period
    out[period - 1] = acc
    alpha = 1.0 / period
    for i in range(period, len(values)):
        acc = alpha * values[i] + (1.0 - alpha) * acc
        out[i] = acc
    return out


def compute_hma_series(closes: list[float], period: int = 65) -> list[float | None]:
    """TradingView HMA: WMA(2*WMA(src, floor(n/2))-WMA(src,n), round(sqrt(n)))."""
    period = max(2, int(period))
    half = max(1, math.floor(period / 2))
    root = max(1, round(math.sqrt(period)))
    wma_half = _wma_series(closes, half)
    wma_full = _wma_series(closes, period)
    diff = [
        (2.0 * wma_half[i] - wma_full[i])
        if wma_half[i] is not None and wma_full[i] is not None else 0.0
        for i in range(len(closes))
    ]
    raw = _wma_series(diff, root)
    first_valid = period + root - 2
    return [value if i >= first_valid else None for i, value in enumerate(raw)]


def _tma_series(values: list[float], period: int) -> list[float | None]:
    period = max(2, int(period))
    len1 = max(1, math.ceil(period / 2))
    len2 = max(1, math.floor(period / 2) + 1)
    first = _sma_series(values, len1)
    out: list[float | None] = [None] * len(values)
    for i in range(len(values)):
        if i >= len2 - 1 and all(v is not None for v in first[i - len2 + 1:i + 1]):
            out[i] = sum(float(v) for v in first[i - len2 + 1:i + 1]) / len2
    return out


def _source_values(candles: list[list], source: str) -> list[float]:
    source = str(source or "close").lower()
    vals = []
    for c in candles:
        o, h, l, cl = (safe_float(c[i], 0.0) for i in (1, 2, 3, 4))
        if source == "open": v = o
        elif source == "high": v = h
        elif source == "low": v = l
        elif source == "hl2": v = (h + l) / 2.0
        elif source == "hlc3": v = (h + l + cl) / 3.0
        elif source == "ohlc4": v = (o + h + l + cl) / 4.0
        else: v = cl
        vals.append(v)
    return vals


def compute_trend_ma_series(candles: list[list], ma_type: str, period: int, source: str = "close") -> list[float | None]:
    values = _source_values(candles, source)
    period = max(2, min(500, int(period)))
    mode = str(ma_type or "HMA").upper()
    if mode == "SMA": return _sma_series(values, period)
    if mode == "EMA": return _ema_series(values, period)
    if mode == "HMA": return compute_hma_series(values, period)
    if mode == "WMA": return _wma_series(values, period)
    if mode == "TMA": return _tma_series(values, period)
    if mode == "RMA": return _rma_series(values, period)
    if mode == "DEMA":
        e1 = _ema_series(values, period)
        e2 = _ema_series([float(v) for v in e1 if v is not None], period)
        # e1 is valid from index zero for Pine-style EMA, so indexes align.
        return [2.0 * e1[i] - e2[i] if e1[i] is not None and e2[i] is not None else None for i in range(len(values))]
    if mode == "TEMA":
        e1 = _ema_series(values, period)
        e2 = _ema_series([float(v) for v in e1 if v is not None], period)
        e3 = _ema_series([float(v) for v in e2 if v is not None], period)
        return [3.0 * (e1[i] - e2[i]) + e3[i] if e1[i] is not None and e2[i] is not None and e3[i] is not None else None for i in range(len(values))]
    if mode == "VWMA":
        vols = [safe_float(c[5], 0.0) for c in candles]
        out: list[float | None] = [None] * len(values)
        for i in range(period - 1, len(values)):
            v_sum = sum(vols[i - period + 1:i + 1])
            if v_sum > 0:
                out[i] = sum(values[j] * vols[j] for j in range(i - period + 1, i + 1)) / v_sum
        return out
    return _ema_series(values, period)


def compute_trend_state(ma_values: list[float | None], candles: list[list], slope_bars: int = 1,
                        require_price_pos: bool = True, neutral_zone: bool = False) -> list[int]:
    """Reproduce Trend MA Pro's persistent bullish/bearish state across the series."""
    slope_bars = max(1, min(10, int(slope_bars)))
    states: list[int] = [0] * len(ma_values)
    state = 0
    for i, ma in enumerate(ma_values):
        if ma is not None and i >= slope_bars and ma_values[i - slope_bars] is not None:
            close = safe_float(candles[i][4], 0.0)
            rising = ma > float(ma_values[i - slope_bars])
            falling = ma < float(ma_values[i - slope_bars])
            bull = rising and (not require_price_pos or close >= ma)
            bear = falling and (not require_price_pos or close <= ma)
            if bull:
                state = 1
            elif bear:
                state = -1
            elif neutral_zone:
                state = 0
        states[i] = state
    return states


def _check_15m_rsi_live_filter(symbol: str, rsi_len: int, buy_level: float, use_ha: bool) -> tuple[bool, str]:
    min_needed = max(35, rsi_len + 20)
    res_15m = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar=15m&limit=300")
    if res_15m.get("code") != "0" or not res_15m.get("data") or len(res_15m["data"]) < min_needed:
        return False, "Chybaju 15M data pre filter"

    candles_15m = list(reversed(res_15m["data"]))
    closes_15m = compute_heikin_ashi_closes(candles_15m) if use_ha else [safe_float(c[4], 0.0) for c in candles_15m]
    rsi_15m_series = _get_effective_rsi_series(closes_15m, rsi_len)
    rsi_15m_live = rsi_15m_series[-1] if rsi_15m_series else None

    if rsi_15m_live is None:
        return False, "Nedostatok dat pre 15M RSI"

    if rsi_15m_live < buy_level:
        return False, f"15M RSI {rsi_15m_live:.1f} < {buy_level:.0f}"

    return True, f"15M RSI {rsi_15m_live:.1f} >= {buy_level:.0f}"


# ==============================================================================
# STRATEGIA (PINE SCRIPT RSI LONG ONLY + 3 BUY ZONY + HA / NORMAL + 1% LOCK & TTP + SL + RSI SELL EXIT)
# ==============================================================================

def evaluate_strategy_sync(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    global MARKET_SCANNER_CACHE
    coin_key = symbol.split("-")[0]
    tf_norm = str(bar_tf or "15m").lower().strip()

    rsi_enabled = bool(SETTINGS.get("rsi_enabled", True))
    rsi_len = max(2, min(100, int(SETTINGS.get("rsi_len", 14))))
    active_buy_zones = get_active_buy_zones()
    sell_level = safe_float(SETTINGS.get("rsi_sell_level"), 60.0)
    only_conf = bool(SETTINGS.get("rsi_only_confirmed", True))
    rsi_sell_exit_enabled = bool(SETTINGS.get("rsi_sell_exit_enabled", True))
    use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
    candle_mode_tag = "HA" if use_ha else "NORM"

    try:
        min_needed = max(35, rsi_len + 20)
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={tf_norm}&limit=300")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < min_needed:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol,
                "price": 0.0,
                "signal_note": "CHYBA DAT",
                "status_color": "muted",
                "exec_signal": "CAKAJ",
                "signal": "NO_DATA",
            }
            return {"buy": False, "buy_zone": "", "sell": False, "sell_reason": "", "block_reason": "", "signal_note": "CHYBA DAT", "signal_candle_ts": ""}

        candles = list(reversed(res["data"]))
        live_candle = candles[-1]
        current_price = safe_float(live_candle[4], 0.0)

        if only_conf:
            eval_candles = [c for c in candles[:-1] if len(c) <= 8 or str(c[8]) == "1"]
            if len(eval_candles) < rsi_len + 3:
                eval_candles = candles[:-1]
        else:
            eval_candles = candles

        closes = compute_heikin_ashi_closes(eval_candles) if use_ha else [safe_float(c[4], 0.0) for c in eval_candles]
        rsi_series = _get_effective_rsi_series(closes, rsi_len)
        ma_type = str(SETTINGS.get("ma_type", "HMA")).upper()
        ma_period = max(2, min(500, int(safe_float(SETTINGS.get("ma_period"), SETTINGS.get("hma_period", 65)))))
        ma_source = str(SETTINGS.get("ma_source", "close")).lower()
        ma_slope_bars = max(1, min(10, int(safe_float(SETTINGS.get("ma_slope_bars"), 1))))
        ma_values = compute_trend_ma_series(eval_candles, ma_type, ma_period, ma_source)
        ma_states = compute_trend_state(ma_values, eval_candles, ma_slope_bars,
                                        bool(SETTINGS.get("ma_require_price_pos", True)),
                                        bool(SETTINGS.get("ma_neutral_zone", False)))
        trend_state = ma_states[-1] if ma_states else 0

        rsi_curr = rsi_series[-1] if len(rsi_series) >= 1 else None
        rsi_prev = rsi_series[-2] if len(rsi_series) >= 2 else None
        signal_candle_ts = str(eval_candles[-1][0]) if eval_candles else ""

        buy_signal = False
        matched_buy_zone = ""
        matched_buy_level = 0.0
        sell_signal = False
        sell_reason = ""
        block_reason = ""

        require_fresh_after_exit = bool(SETTINGS.get("require_fresh_buy_after_exit", True))
        cooldown_sec = max(0.0, safe_float(SETTINGS.get("reentry_cooldown_sec"), 900.0))
        sec_since_last_trade = time.time() - safe_float(LAST_TRADE_TIME.get(coin_key), 0.0) if coin_key in LAST_TRADE_TIME else 999999.0

        filter_15m_info = ""
        hma_filter_info = ""
        zones_summary = "/".join(f"{lvl:.0f}" for _, lvl in active_buy_zones) if active_buy_zones else "OFF"
        if rsi_curr is None or rsi_prev is None:
            signal_note = f"Nedostatok dat pre RSI [{candle_mode_tag}]"
        else:
            crossed_zones = [
                (z_name, z_lvl)
                for z_name, z_lvl in active_buy_zones
                if (rsi_prev <= z_lvl) and (rsi_curr > z_lvl)
            ]
            crossover_buy = len(crossed_zones) > 0
            if crossover_buy:
                matched_buy_zone, matched_buy_level = crossed_zones[0]

            crossunder_sell = (rsi_prev >= sell_level) and (rsi_curr < sell_level)

            highest_active_buy = max((z_lvl for _, z_lvl in active_buy_zones), default=0.0)
            if active_buy_zones and (rsi_curr <= highest_active_buy or rsi_prev <= highest_active_buy):
                RSI_WAS_BELOW_BUY_LEVEL[coin_key] = True

            if not rsi_enabled:
                block_reason = "RSI indikator vypnuty"
            elif not active_buy_zones:
                block_reason = "Vsetky 3 BUY hladiny su vypnute"
            elif crossover_buy:
                if coin_key in ACTIVE_TRADES:
                    block_reason = "Token uz je nakupeny"
                elif LAST_EXECUTED_SIGNAL_CANDLE_TS.get(coin_key) == signal_candle_ts:
                    block_reason = "Cakam na novy RSI BUY signal po predaji"
                elif require_fresh_after_exit and AWAITING_FRESH_BUY_AFTER_EXIT.get(coin_key, False):
                    if RSI_WAS_BELOW_BUY_LEVEL.get(coin_key, False) and sec_since_last_trade >= cooldown_sec:
                        AWAITING_FRESH_BUY_AFTER_EXIT[coin_key] = False
                        RSI_WAS_BELOW_BUY_LEVEL[coin_key] = False
                        buy_signal = True
                    else:
                        rem = max(0, int(cooldown_sec - sec_since_last_trade))
                        if not RSI_WAS_BELOW_BUY_LEVEL.get(coin_key, False):
                            block_reason = f"Po predaji cakam na pokles RSI <= {matched_buy_level:.0f} a novy BUY"
                        else:
                            block_reason = f"Pauza po predaji ({rem}s) pred novym BUY"
                else:
                    if sec_since_last_trade < cooldown_sec:
                        rem = max(0, int(cooldown_sec - sec_since_last_trade))
                        block_reason = f"Pauza po obchode ({rem}s)"
                    else:
                        RSI_WAS_BELOW_BUY_LEVEL[coin_key] = False
                        buy_signal = True

                if buy_signal and bool(SETTINGS.get("hma_enabled", False)):
                    trend_name = f"{ma_type}({ma_period})"
                    if trend_state != 1:
                        buy_signal = False
                        trend_lbl = "RED" if trend_state == -1 else "NEUTRAL"
                        block_reason = f"{trend_name} {trend_lbl} – BUY zablokovaný"
                        hma_filter_info = f" | {trend_name} {trend_lbl}"
                    else:
                        hma_filter_info = f" | {trend_name} GREEN"

                if buy_signal and bool(SETTINGS.get("rsi_15m_filter_enabled", False)) and tf_norm in SUB_15M_TIMEFRAMES:
                    ok_15m, msg_15m = _check_15m_rsi_live_filter(symbol, rsi_len, matched_buy_level, use_ha)
                    filter_15m_info = f" | {msg_15m}"
                    if not ok_15m:
                        buy_signal = False
                        block_reason = msg_15m

            if rsi_enabled and rsi_sell_exit_enabled and crossunder_sell:
                if LAST_EXECUTED_SELL_CANDLE_TS.get(coin_key) != signal_candle_ts:
                    sell_signal = True
                    sell_reason = f"RSI SELL [{candle_mode_tag}] (pretnutie {sell_level:.1f} zhora nadol)"

            conf_tag = "ZAVRETA" if only_conf else "LIVE"
            smooth_tag = ""
            smooth_mode = str(SETTINGS.get("rsi_smooth_mode", "SMA" if SETTINGS.get("rsi_smooth_enabled", False) else "NONE")).upper()
            if smooth_mode != "NONE":
                sl_lbl = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
                smooth_tag = f" [{smooth_mode}({sl_lbl})]"
            ma_state_lbl = "GREEN" if trend_state == 1 else "RED" if trend_state == -1 else "NEUTRAL"
            signal_note = f"[{candle_mode_tag}] RSI({rsi_len}){smooth_tag}: {rsi_curr:.2f} (pred {rsi_prev:.2f}) | Buy>{zones_summary} / Sell<{sell_level:.0f} [{conf_tag}] | {ma_type}({ma_period}) {ma_state_lbl}{filter_15m_info}{hma_filter_info}"

        is_in_trade = coin_key in ACTIVE_TRADES

        if is_in_trade:
            t_obj = ACTIVE_TRADES.get(coin_key, {})
            ttp_on = bool(t_obj.get("ttp_active", False))
            stop_p = safe_float(t_obj.get("active_stop_price"), 0.0)
            if sell_signal:
                exec_sig = f"RSI SELL [{candle_mode_tag}]"
                status_color = "red"
                sig_code = "SELL"
            elif ttp_on:
                exec_sig = f"TTP LOCK @ {stop_p:.4f}"
                status_color = "green"
                sig_code = "TTP"
            elif bool(t_obj.get("be_active", False)):
                exec_sig = f"BREAK-EVEN @ {stop_p:.4f}"
                status_color = "orange"
                sig_code = "BE"
            else:
                exec_sig = f"V POZICII (SL {stop_p:.4f})" if stop_p > 0 else "V POZICII"
                status_color = "orange"
                sig_code = "HOLD"
        elif buy_signal and not exit_only_for_active:
            zone_tag = f"{matched_buy_zone}@{matched_buy_level:.0f}" if matched_buy_zone else "BUY"
            exec_sig = f"RSI {zone_tag} [{candle_mode_tag}]"
            status_color = "green"
            sig_code = "BUY"
        elif block_reason:
            exec_sig = f"BLOK ({block_reason})"
            status_color = "orange"
            sig_code = "BLOK"
        else:
            exec_sig = f"CAKAJ [{candle_mode_tag}]"
            status_color = "muted"
            sig_code = "WAIT"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(current_price, 6),
            "rsi_val": round(rsi_curr, 2) if rsi_curr is not None else None,
            "signal_note": signal_note,
            "status_color": status_color,
            "exec_signal": exec_sig,
            "signal": sig_code,
        }

        return {
            "buy": False if exit_only_for_active else buy_signal,
            "buy_zone": f"{matched_buy_zone} ({matched_buy_level:.0f})" if matched_buy_zone else "",
            "sell": sell_signal,
            "sell_reason": sell_reason,
            "block_reason": block_reason,
            "signal_note": signal_note,
            "signal_candle_ts": signal_candle_ts,
            "signal_reference_price": safe_float(eval_candles[-1][4], 0.0) if eval_candles else 0.0,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "buy_zone": "", "sell": False, "sell_reason": "", "block_reason": "", "signal_note": "CHYBA", "signal_candle_ts": ""}


async def evaluate_strategy(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_strategy_sync, symbol, bar_tf, exit_only_for_active)


# ==============================================================================
# VYKONAVANIE OBCHODOV (EXEKUCIA NAKUPU A PREDAJA NA OKX DEMO UCTE)
# ==============================================================================

async def get_instrument_tick_size(inst_id: str) -> float:
    """Return OKX SPOT tickSz cached by get_instrument_rules_sync()."""
    cached = safe_float(_INSTRUMENT_TICK_CACHE.get(inst_id), 0.0)
    if cached > 0:
        return cached
    await asyncio.to_thread(get_instrument_rules_sync, inst_id)
    return safe_float(_INSTRUMENT_TICK_CACHE.get(inst_id), 0.0)


def build_live_ioc_buy_plan(
    asks: list,
    quote_budget: float,
    lot_sz: float,
    min_sz: float,
    tick_sz: float,
    max_ask_premium_pct: float = 0.10,
) -> tuple[dict | None, str]:
    """Build a capped SPOT IOC buy using LIVE asks; never price above the cap.

    The cap is relative to the LIVE best ask, not to the signal candle close.
    The returned quantity is base currency, as required by a SPOT limit/IOC order.
    """
    if not isinstance(asks, list) or not asks:
        return None, "LIVE order book neobsahuje ASK úrovne"
    if quote_budget <= 0 or lot_sz <= 0 or min_sz <= 0 or tick_sz <= 0:
        return None, "Neplatný rozpočet alebo obchodné pravidlá (lotSz/minSz/tickSz)"

    valid_asks = []
    for level in asks:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        px = safe_float(level[0], 0.0)
        qty = safe_float(level[1], 0.0)
        if px > 0 and qty > 0:
            valid_asks.append((px, qty))
    if not valid_asks:
        return None, "LIVE order book nemá platné ASK ceny/množstvá"
    valid_asks.sort(key=lambda x: x[0])
    best_ask = valid_asks[0][0]

    premium = max(0.0, min(5.0, safe_float(max_ask_premium_pct, 0.10)))
    cap_raw = Decimal(str(best_ask)) * (Decimal("1") + Decimal(str(premium)) / Decimal("100"))
    tick_dec = Decimal(str(tick_sz))
    if tick_dec <= 0:
        return None, "Neplatný tickSz"
    cap_steps = (cap_raw / tick_dec).to_integral_value(rounding=ROUND_DOWN)
    cap_dec = cap_steps * tick_dec
    if cap_dec < Decimal(str(best_ask)):
        return None, "Cenový strop po zaokrúhlení je pod LIVE best ASK"
    tick_decimals = max(0, -tick_dec.normalize().as_tuple().exponent)
    limit_px_str = f"{cap_dec:.{tick_decimals}f}"
    limit_px = float(cap_dec)

    # Size is calculated from the cap, so order notional cannot exceed quote_budget.
    raw_amount = quote_budget / limit_px
    formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
    if not formatted_sz:
        return None, f"Množstvo nedosahuje OKX minSz ({min_sz})"
    target_qty = safe_float(formatted_sz, 0.0)
    if target_qty <= 0:
        return None, "Vypočítané množstvo BUY je nulové"

    remaining = target_qty
    estimated_quote = 0.0
    available_within_cap = 0.0
    for px, qty in valid_asks:
        if px > limit_px + max(1e-12, tick_sz * 1e-8):
            break
        available_within_cap += qty
        take = min(remaining, qty)
        estimated_quote += take * px
        remaining -= take
        if remaining <= max(1e-12, target_qty * 1e-10):
            remaining = 0.0
            break
    if remaining > max(1e-12, target_qty * 1e-10):
        return None, (
            f"Nedostatočná LIVE ASK likvidita do cenového stropu {limit_px_str}; "
            f"potrebné {target_qty:.10f}, dostupné {available_within_cap:.10f}"
        )

    return {
        "best_ask": best_ask,
        "limit_px": limit_px,
        "limit_px_str": limit_px_str,
        "sz": formatted_sz,
        "target_qty": target_qty,
        "estimated_vwap": estimated_quote / target_qty,
        "estimated_quote": estimated_quote,
        "max_ask_premium_pct": premium,
    }, ""


async def build_live_ioc_buy_plan_for_symbol(inst_id: str, quote_budget: float, lot_sz: float, min_sz: float) -> tuple[dict | None, str]:
    """Fetch the LIVE order book and create a capped IOC plan for one SPOT pair."""
    book_res = await okx_public_request(
        "/api/v5/market/books?" + urllib.parse.urlencode({"instId": inst_id, "sz": "50"})
    )
    if book_res.get("code") != "0" or not book_res.get("data"):
        return None, f"Nepodarilo sa načítať OKX LIVE order book: {book_res.get('msg', 'bez dát')}"
    tick_sz = await get_instrument_tick_size(inst_id)
    if tick_sz <= 0:
        return None, "Nepodarilo sa načítať platný OKX tickSz; BUY je z bezpečnostných dôvodov zablokovaný"
    premium = safe_float(SETTINGS.get("demo_live_max_ask_premium_pct"), 0.10)
    return build_live_ioc_buy_plan(
        book_res["data"][0].get("asks", []), quote_budget, lot_sz, min_sz, tick_sz, premium
    )


async def execute_autonomous_buy(okx_symbol: str, source: str = "AUTO", signal_candle_ts: str = "", buy_zone: str = "", signal_reference_price: float = 0.0):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_EXECUTED_SIGNAL_CANDLE_TS
    unwind_coin = ""
    async with trade_lock:
        if not STATE_PERSISTENCE_OK:
            log_event("BUY zablokovaný: stav bota sa nepodarilo bezpečne uložiť na disk.", persist=False)
            return
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0]
        now_ts = time.time()
        max_allowed = int(SETTINGS.get("max_parallel", 4))

        if coin_name in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_allowed:
            return
        if signal_candle_ts and LAST_EXECUTED_SIGNAL_CANDLE_TS.get(coin_name) == signal_candle_ts:
            return

        quote_ccy = okx_symbol.split("-")[-1].upper()
        free_capital = await fetch_account_capital(quote_ccy)
        budget_cap = safe_float(SETTINGS.get("max_budget_cap"), 1000.0)
        # Delíme počtom VOĽNÝCH slotov (nie max_parallel), inak by každá ďalšia pozícia bola menšia.
        open_slots = max(1, max_allowed - len(ACTIVE_TRADES))
        allocated_capital_base = free_capital / open_slots

        if SETTINGS.get("compounding_enabled", False):
            safe_budget = allocated_capital_base * 0.98
        else:
            safe_budget = min(allocated_capital_base * 0.98, budget_cap)

        if safe_budget < 5.0:
            log_event(f"Nedostatok dostupných prostriedkov v {quote_ccy} na {OKX_ACCOUNT_MODE} účte: {free_capital:.2f} {quote_ccy}")
            return

        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        # Ak predchádzajúci pokus skončil neistým stavom, obnovujeme existujúcu
        # objednávku podľa clOrdId/ordId. Nový cenový plán sa používa iba pre nový BUY.
        pending_buy = PENDING_BUY_ORDERS.get(coin_name)
        live_plan = None
        if pending_buy:
            # Existing pending order: do not create a new LIVE plan or resend it.
            # Its clOrdId/ordId is recovered by the unchanged block below.
            client_order_id = str(pending_buy.get("clOrdId") or "")
            ord_id = str(pending_buy.get("ordId") or "")
            current_price = safe_float(pending_buy.get("live_best_ask"), 0.0)
            formatted_sz = str(pending_buy.get("sz") or "")
        else:
            live_plan, plan_error = await build_live_ioc_buy_plan_for_symbol(
                okx_symbol, safe_budget, lot_sz, min_sz
            )
            if not live_plan:
                log_block_throttled(okx_symbol, f"LIVE cenová kontrola: {plan_error}", cooldown_sec=180.0)
                return
            current_price = safe_float(live_plan.get("best_ask"), 0.0)
            formatted_sz = str(live_plan.get("sz") or "")
            if current_price <= 0 or not formatted_sz:
                log_event(f"BUY {okx_symbol} zablokovaný: neplatný LIVE cenový plán.", persist=True)
                return

        LAST_TRADE_TIME[coin_name] = now_ts

        # Ak predchádzajúci pokus skončil neistým stavom, najprv obnov tú istú
        # objednávku cez clOrdId. Nikdy neposielaj druhý BUY len preto, že POST timeoutol.
        if pending_buy:
            client_order_id = str(pending_buy.get("clOrdId") or "")
            ord_id = str(pending_buy.get("ordId") or "")
            if not ord_id and client_order_id:
                recovered = await fetch_order_by_client_id(okx_symbol, client_order_id, retries=4)
                if recovered.get("code") == "0" and recovered.get("data"):
                    ord_id = str(recovered["data"][0].get("ordId") or "")
                    if ord_id:
                        pending_buy["ordId"] = ord_id
                        save_persistent_data()
            if not ord_id:
                log_event(f"BUY {okx_symbol}: čakám na overenie predchádzajúcej objednávky clOrdId={client_order_id}; nový BUY neposielam.", persist=True)
                return
        else:
            client_order_id = make_client_order_id("buy")
            PENDING_BUY_ORDERS[coin_name] = {
                "instId": okx_symbol, "clOrdId": client_order_id, "ordId": "",
                "created_at": time.time(), "source": source, "buy_zone": buy_zone,
                "signal_candle_ts": signal_candle_ts,
                "ordType": "ioc", "sz": formatted_sz,
                "target_quote": safe_budget,
                "limit_px": live_plan["limit_px_str"],
                "live_best_ask": live_plan["best_ask"],
                "live_estimated_vwap": live_plan["estimated_vwap"],
                "signal_reference_price": safe_float(signal_reference_price, 0.0),
            }
            save_persistent_data()
            order_body = json.dumps({
                "instId": okx_symbol,
                "tdMode": "cash",
                "side": "buy",
                "ordType": "ioc",
                "sz": formatted_sz,
                "px": live_plan["limit_px_str"],
                "clOrdId": client_order_id,
            })
            order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            if okx_order_ack_accepted(order_res):
                order_ack = order_res["data"][0]
                ord_id = str(order_ack.get("ordId") or "")
            else:
                # Pri nejednoznačnej chybe siete over, či OKX objednávku prijalo.
                recovered = await fetch_order_by_client_id(okx_symbol, client_order_id, retries=4)
                if recovered.get("code") == "0" and recovered.get("data"):
                    ord_id = str(recovered["data"][0].get("ordId") or "")
                elif str(order_res.get("code")) not in {"-1", ""}:
                    PENDING_BUY_ORDERS.pop(coin_name, None)
                    save_persistent_data()
                    err_msg = order_res.get("msg", "Neznama chyba OKX")
                    rejected_at_ts = time.time()
                    DEMO_REJECTED_COOLDOWN[okx_symbol] = rejected_at_ts + DEMO_REJECTED_COOLDOWN_SEC
                    log_event(f"Par {okx_symbol} odmietnuty ({err_msg}) - pauza {int(DEMO_REJECTED_COOLDOWN_SEC // 60)} min.")
                    return
                else:
                    log_event(f"BUY {okx_symbol}: výsledok odoslania je neistý; clOrdId={client_order_id}. Nový BUY neposielam, kým OKX nepotvrdí stav.", persist=True)
                    return

            if not ord_id:
                log_event(f"OKX BUY {okx_symbol}: chýba ordId; clOrdId={client_order_id} zostáva blokovaný do overenia na OKX.", persist=True)
                return
            PENDING_BUY_ORDERS[coin_name]["ordId"] = ord_id
            save_persistent_data()

        if not ord_id:
            log_event(f"OKX BUY {okx_symbol}: burza nevrátila ordId; nový BUY je zablokovaný do overenia clOrdId={client_order_id}.", persist=True)
            return

        final_detail, terminal_confirmed = await wait_for_order_terminal(okx_symbol, ord_id, max_wait_sec=5.0)
        if not terminal_confirmed:
            log_event(f"OKX BUY {okx_symbol} ordId={ord_id}: konečný stav sa nepodarilo potvrdiť. Ďalší BUY je zablokovaný, aby sa objednávky neprekrývali.", persist=True)
            return
        details_res = {"code": "0", "msg": "", "data": [final_detail]} if final_detail else await fetch_order_execution_details(okx_symbol, ord_id)
        if details_res.get("code") != "0" or not details_res.get("data"):
            log_event(f"OKX BUY {okx_symbol} ordId={ord_id}: nepodarilo sa načítať konečnú exekúciu ({details_res.get('msg')}). Ďalší BUY je zablokovaný.", persist=True)
            return

        execution = normalize_order_execution(details_res["data"][0], "buy", okx_symbol)
        gross_filled_amount = safe_float(execution.get("accFillSz"), 0.0)
        coin_amount = safe_float(execution.get("net_base_qty"), 0.0)
        current_price = safe_float(execution.get("avgPx"), 0.0)
        actual_spent_quote = safe_float(execution.get("quote_value"), 0.0)

        # Persist every actual IOC fill for tax/accounting, including a sub-minSz
        # remainder that the exchange may have filled before cancelling the rest.
        buy_fills = await fetch_order_fills_history(okx_symbol, ord_id) if gross_filled_amount > 0 else []
        if buy_fills:
            append_accounting_fills(buy_fills, source=source, reason=buy_zone, client_order_id_override=client_order_id)

        if gross_filled_amount <= 0 or coin_amount <= 0 or current_price <= 0 or actual_spent_quote <= 0:
            PENDING_BUY_ORDERS.pop(coin_name, None)
            save_persistent_data()
            log_event(f"OKX BUY {okx_symbol} ordId={ord_id}: IOC sa skončil bez fillu; ďalší BUY môže vzniknúť až po novom signále.", persist=True)
            return
        if coin_amount < min_sz:
            PENDING_BUY_ORDERS.pop(coin_name, None)
            save_persistent_data()
            log_event(
                f"OKX BUY {okx_symbol} ordId={ord_id}: IOC vytvoril iba zvyškový fill {coin_amount:.10f}, "
                f"nižší než minSz {min_sz}. Fill bol zaevidovaný v účtovníctve; zostatok je pod minimom na nový spot predaj.",
                persist=True,
            )
            return

        # Kontrola naplnenia: IOC objednávka sa môže vyplniť len sčasti (tenká kniha, pohyb ceny).
        planned_qty = safe_float(formatted_sz, 0.0)
        fill_ratio = (gross_filled_amount / planned_qty) if planned_qty > 0 else 1.0
        target_quote = safe_float((pending_buy or {}).get("target_quote"), safe_budget)
        min_fill_ratio = max(0.0, min(1.0, safe_float(SETTINGS.get("min_buy_fill_pct"), 95.0) / 100.0))
        partial_fill = fill_ratio < 0.995
        unwind_after_open = partial_fill and fill_ratio < min_fill_ratio

        entry_fee_quote = safe_float(execution.get("quote_fee"), 0.0)
        init_net_quote = -entry_fee_quote
        init_net_pct = (init_net_quote / actual_spent_quote * 100.0) if actual_spent_quote > 0 else 0.0

        use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
        mode_label = "HA" if use_ha else "NORM"
        only_conf = bool(SETTINGS.get("rsi_only_confirmed", True))
        candle_sl_enabled = bool(SETTINGS.get("candle_sl_enabled", False))
        candle_sl_lookback = max(1, min(3, int(safe_float(SETTINGS.get("candle_sl_lookback"), 2))))
        sl_enabled = bool(SETTINGS.get("sl_enabled", True))
        sl_pct = max(0.05, safe_float(SETTINGS.get("sl_pct"), 1.2))

        initial_stop = 0.0
        candle_sl_active = False
        if candle_sl_enabled:
            wick_stop = await compute_candle_wick_sl(
                okx_symbol,
                CURRENT_TIMEFRAME.lower(),
                current_price,
                lookback=candle_sl_lookback,
                use_ha=use_ha,
                only_conf=only_conf,
            )
            if wick_stop is not None and 0 < wick_stop < current_price:
                initial_stop = wick_stop
                candle_sl_active = True
            elif sl_enabled:
                initial_stop = current_price * (1.0 - sl_pct / 100.0)
        elif sl_enabled:
            initial_stop = current_price * (1.0 - sl_pct / 100.0)

        if signal_candle_ts:
            LAST_EXECUTED_SIGNAL_CANDLE_TS[coin_name] = signal_candle_ts
        AWAITING_FRESH_BUY_AFTER_EXIT[coin_name] = False
        RSI_WAS_BELOW_BUY_LEVEL[coin_name] = False

        zone_suffix = f" · {buy_zone}" if buy_zone else ""
        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "ttp_active": False,
            "be_active": False,
            "candle_sl_active": candle_sl_active,
            "candle_sl_lookback": candle_sl_lookback,
            "active_stop_price": initial_stop,
            "amount": coin_amount,
            "net_base_qty": coin_amount,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "bought_at": execution.get("fill_time_utc") or get_sk_time_str(),
            "fill_time_utc": execution.get("fill_time_utc", ""),
            "market_pair": okx_symbol,
            "quote_ccy": quote_ccy,
            "invested_quote": actual_spent_quote,
            "entry_fee_quote": entry_fee_quote,
            # Legacy fields retained only for USDC compatibility.
            "invested_usdc": actual_spent_quote if quote_ccy == "USDC" else 0.0,
            "entry_fee_usdc": entry_fee_quote if quote_ccy == "USDC" else 0.0,
            "entry_fee": execution.get("fee", 0.0),
            "entry_fee_ccy": execution.get("feeCcy", ""),
            "entry_ord_id": ord_id,
            "entry_cl_ord_id": client_order_id,
            "entry_fill_sz": execution.get("accFillSz", 0.0),
            "est_total_fee_quote": entry_fee_quote,
            "est_total_fee_usdc": entry_fee_quote if quote_ccy == "USDC" else 0.0,
            "gross_pnl_pct": 0.0,
            "gross_pnl_quote": 0.0,
            "gross_pnl_usdc": 0.0,
            "live_pnl_pct": round(init_net_pct, 3),
            "live_pnl_quote": round(init_net_quote, 8),
            "live_pnl_usdc": round(init_net_quote, 8) if quote_ccy == "USDC" else 0.0,
            "tf": CURRENT_TIMEFRAME,
            "candle_mode": mode_label,
            "source": source,
            "buy_zone": buy_zone,
            "signal_candle_ts": signal_candle_ts,
            "entry_signal_reference_price": safe_float(signal_reference_price, 0.0),
            "entry_live_best_ask": safe_float((pending_buy or {}).get("live_best_ask"), safe_float((live_plan or {}).get("best_ask"), 0.0)),
            "entry_live_estimated_vwap": safe_float((pending_buy or {}).get("live_estimated_vwap"), safe_float((live_plan or {}).get("estimated_vwap"), 0.0)),
            "entry_limit_price_cap": safe_float((pending_buy or {}).get("limit_px"), safe_float((live_plan or {}).get("limit_px"), 0.0)),
            "target_quote": target_quote,
            "planned_qty": planned_qty,
            "fill_ratio": round(fill_ratio, 4),
            "partial_fill": partial_fill,
            "partial_fill_unwind": unwind_after_open,
        }
        if not buy_fills:
            log_event(f"Účtovné fill detaily BUY {okx_symbol} ordId={ord_id} sa zatiaľ nepodarilo načítať; doplní ich automatická OKX synchronizácia.", persist=True)
        PENDING_BUY_ORDERS.pop(coin_name, None)
        save_persistent_data()

        sl_info = ""
        if candle_sl_active and initial_stop > 0:
            sl_info = f" | Knot SL ({candle_sl_lookback}sv {mode_label}): {initial_stop:.4f}"
        elif initial_stop > 0:
            sl_info = f" | SL: {initial_stop:.4f}"

        live_best_ask_log = safe_float((pending_buy or {}).get("live_best_ask"), safe_float((live_plan or {}).get("best_ask"), 0.0))
        live_limit_cap_log = safe_float((pending_buy or {}).get("limit_px"), safe_float((live_plan or {}).get("limit_px"), 0.0))
        signal_price_log = safe_float(signal_reference_price, 0.0)
        log_event(
            f"NAKUP [{source}{zone_suffix}] [{CURRENT_TIMEFRAME}/{mode_label}]: {okx_symbol} @ {current_price:.8f} {quote_ccy} | "
            f"LIVE ASK: {live_best_ask_log:.8f} | LIVE cap: {live_limit_cap_log:.8f} | "
            f"Signálová sviečka: {signal_price_log:.8f} | Fill: {execution['accFillSz']:.8f} | "
            f"Net base: {coin_amount:.8f} | Fee: {execution['fee']} {execution['feeCcy']} | "
            f"Naplnenie: {fill_ratio * 100:.1f}% ({actual_spent_quote:.2f}/{target_quote:.2f} {quote_ccy}) | "
            f"ordId: {ord_id} | clOrdId: {client_order_id} | UTC: {execution.get('fill_time_utc')}{sl_info}",
            persist=True,
        )
        if partial_fill:
            log_event(
                f"ČIASTOČNÝ FILL BUY {okx_symbol}: kúpené {actual_spent_quote:.2f} z plánovaných {target_quote:.2f} {quote_ccy} "
                f"({fill_ratio * 100:.1f}%). "
                + ("Pod limitom min_buy_fill_pct, pozícia sa hneď predá späť a nezapočíta do W/L."
                   if unwind_after_open else "Pozícia sa ponecháva a spravuje normálne."),
                persist=True,
            )
            if unwind_after_open:
                DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
                unwind_coin = coin_name
        await asyncio.to_thread(
            send_telegram_msg,
            "\n".join([
                f"<b>NAKUP [{source}{zone_suffix} · {CURRENT_TIMEFRAME}/{mode_label}] ({OKX_ACCOUNT_MODE})</b>",
                f"<b>Par:</b> {okx_symbol}",
                f"<b>Vstup DEMO:</b> {current_price:.8f}",
                f"<b>LIVE ASK:</b> {live_best_ask_log:.8f}",
                f"<b>LIVE cenový strop:</b> {live_limit_cap_log:.8f}",
                f"<b>Net množstvo:</b> {coin_amount:.8f}",
                f"<b>Naplnenie:</b> {fill_ratio * 100:.1f}% ({actual_spent_quote:.2f}/{target_quote:.2f} {quote_ccy})",
                f"<b>Poplatok:</b> {execution['fee']} {execution['feeCcy']}",
                f"<b>ordId:</b> {ord_id}",
                f"<b>UTC:</b> {execution.get('fill_time_utc')}",
            ])
        )

    # close_trade_position si berie trade_lock sám, preto unwind spúšťame až po jeho uvoľnení.
    if unwind_coin:
        await unwind_partial_buy(unwind_coin)


async def unwind_partial_buy(coin: str):
    """Predá späť zlomkový BUY fill (pod min_buy_fill_pct), aby drobná pozícia neblokovala slot."""
    for attempt in range(3):
        trade = ACTIVE_TRADES.get(coin)
        if not trade:
            return
        pct = safe_float(trade.get("fill_ratio"), 0.0) * 100.0
        await close_trade_position(coin, f"Čiastočný BUY fill {pct:.1f}% - okamžité zrušenie")
        if coin not in ACTIVE_TRADES:
            return
        await asyncio.sleep(5.0)
    if coin in ACTIVE_TRADES:
        warn = (f"UPOZORNENIE {coin}: zlomkovú pozíciu sa nepodarilo okamžite predať. "
                f"Spravuje ju bežný výstup (SL/TTP); skontroluj OKX.")
        log_event(warn, persist=True)
        await asyncio.to_thread(send_telegram_msg, warn)


async def fetch_coin_balance_snapshot(coin_ccy: str) -> dict | None:
    """Return OKX spot balance fields; None means the exchange state is unknown."""
    try:
        res = await okx_request("GET", f"/api/v5/account/balance?ccy={coin_ccy.upper()}")
        if res.get("code") == "0":
            for acc in res.get("data", []):
                for item in acc.get("details", []):
                    if str(item.get("ccy", "")).upper() == coin_ccy.upper():
                        return {
                            "avail": safe_float(item.get("availBal"), 0.0),
                            "frozen": safe_float(item.get("frozenBal"), 0.0),
                            "order_frozen": safe_float(item.get("ordFrozen"), 0.0),
                            "cash": safe_float(item.get("cashBal"), 0.0),
                        }
            return {"avail": 0.0, "frozen": 0.0, "order_frozen": 0.0, "cash": 0.0}
    except Exception as exc:
        print(f"[APEX] fetch_coin_balance_snapshot {coin_ccy}: {type(exc).__name__}: {exc}", flush=True)
    return None


async def fetch_coin_available_balance(coin_ccy: str) -> float | None:
    snapshot = await fetch_coin_balance_snapshot(coin_ccy)
    return snapshot.get("avail", 0.0) if snapshot is not None else None


async def close_trade_position(coin: str, reason: str, sell_candle_ts: str = ""):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_EXECUTED_SELL_CANDLE_TS
    async with trade_lock:
        if coin not in ACTIVE_TRADES:
            return
        trade = ACTIVE_TRADES[coin]
        now_ts = time.time()
        if now_ts < safe_float(trade.get("sell_retry_after"), 0.0):
            return

        symbol = trade["market_pair"]
        sell_ok = False
        try:
            pending_ord_id = str(trade.get("pending_sell_ord_id") or "")
            pending_order_detail = None
            if pending_ord_id:
                pending_path = "/api/v5/trade/order?" + urllib.parse.urlencode({"instId": symbol, "ordId": pending_ord_id})
                pending_res = await okx_request("GET", pending_path)
                if pending_res.get("code") != "0" or not pending_res.get("data"):
                    trade["sell_retry_after"] = time.time() + 30.0
                    log_event(f"SELL {symbol}: neviem overiť predchádzajúci ordId={pending_ord_id}; nový SELL neposielam.", persist=True)
                    return
                pending_order_detail = pending_res["data"][0]
                pending_state = str(pending_order_detail.get("state", "")).lower()
                if pending_state in {"live", "partially_filled"}:
                    trade["sell_retry_after"] = time.time() + 5.0
                    log_event(f"SELL {symbol}: predchádzajúci ordId={pending_ord_id} je stále aktívny; čakám bez novej objednávky.", persist=True)
                    return

            ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
            curr_p = (
                safe_float(ticker_res["data"][0]["last"])
                if ticker_res.get("code") == "0" and ticker_res.get("data")
                else safe_float(trade.get("current_price"), trade["entry_price"])
            )

            lot_sz = trade.get("lot_sz", 0.01)
            min_sz = trade.get("min_sz", 0.01)
            sell_amount = safe_float(trade.get("net_base_qty", trade["amount"]), 0.0)

            balance_snapshot = await fetch_coin_balance_snapshot(coin)
            if balance_snapshot is not None:
                real_avail = balance_snapshot["avail"]
                total_spot_balance = max(
                    balance_snapshot["cash"],
                    balance_snapshot["avail"] + balance_snapshot["frozen"],
                    balance_snapshot["avail"] + balance_snapshot["order_frozen"],
                )
                # Ručný predaj na OKX zosúlaď len vtedy, keď burza potvrdí nulový
                # celkový spot zostatok (nie iba nulový voľný zostatok).
                if (pending_order_detail is None
                        and not trade.get("pending_sell_cl_ord_id")
                        and total_spot_balance < max(min_sz * 0.01, 1e-12)
                        and not trade.get("pending_sell_ord_id")):
                    log_event(
                        f"EXTERNÉ UZAVRETIE / PREVOD {symbol}: OKX potvrdilo nulový spot zostatok. "
                        f"Lokálnu pozíciu odstraňujem bez započítania do CLOSED_TRADES_HISTORY, "
                        f"pretože chýbajú overené fill-y, predajná cena a poplatky; PnL zostáva neznámy.",
                        persist=True,
                    )
                    ACTIVE_TRADES.pop(coin, None)
                    save_persistent_data()
                    return
                if (pending_order_detail is None
                        and not trade.get("pending_sell_cl_ord_id")
                        and real_avail < min_sz):
                    trade["sell_retry_after"] = now_ts + 60.0
                    log_event(
                        f"SELL POZASTAVENÝ {symbol}: voľný zostatok {real_avail:.10f} je pod minSz {min_sz}, "
                        f"ale celkový/uzamknutý zostatok je {total_spot_balance:.10f}. "
                        f"Lokálnu pozíciu ponechávam; čakám na uvoľnenie tokenov.",
                        persist=True,
                    )
                    return
                if pending_order_detail is None and not trade.get("pending_sell_cl_ord_id"):
                    sell_amount = min(sell_amount, real_avail)

            fmt_sz = format_amount(sell_amount, lot_sz, min_sz)
            if not fmt_sz:
                log_event(f"Predaj {symbol}: net množstvo {sell_amount} je pod minimom burzy.", persist=True)
                return

            # Resume a known order first. A persisted clOrdId is never blindly resubmitted.
            if pending_order_detail is not None:
                client_order_id = str(trade.get("pending_sell_cl_ord_id") or "")
                sell_res = {"code": "0", "msg": "Recovered by ordId", "data": [pending_order_detail]}
            elif trade.get("pending_sell_cl_ord_id"):
                client_order_id = str(trade["pending_sell_cl_ord_id"])
                recovered_sell = await fetch_order_by_client_id(symbol, client_order_id, retries=4)
                if recovered_sell.get("code") != "0" or not recovered_sell.get("data"):
                    trade["sell_retry_after"] = time.time() + 30.0
                    log_event(f"SELL {symbol}: čakám na overenie predchádzajúceho clOrdId={client_order_id}; nový SELL neposielam.", persist=True)
                    return
                sell_res = recovered_sell
            else:
                client_order_id = make_client_order_id("sell")
                trade["pending_sell_cl_ord_id"] = client_order_id
                save_persistent_data()
                order_body = json.dumps({
                    "instId": symbol,
                    "tdMode": "cash",
                    "side": "sell",
                    "ordType": "market",
                    "sz": fmt_sz,
                    "clOrdId": client_order_id,
                })
                sell_res = await okx_request("POST", "/api/v5/trade/order", order_body)
                if not okx_order_ack_accepted(sell_res):
                    recovered_sell = await fetch_order_by_client_id(symbol, client_order_id, retries=4)
                    if recovered_sell.get("code") == "0" and recovered_sell.get("data"):
                        sell_res = recovered_sell
                    else:
                        explicit_reject = (
                            str(sell_res.get("code")) == "0"
                            and isinstance(sell_res.get("data"), list)
                            and bool(sell_res["data"])
                            and any(str(item.get("sCode", "0")) != "0" for item in sell_res["data"] if isinstance(item, dict))
                        )
                        if explicit_reject:
                            trade.pop("pending_sell_cl_ord_id", None)
                        fail_cnt = int(trade.get("sell_fail_count", 0)) + 1
                        trade["sell_fail_count"] = fail_cnt
                        trade["sell_retry_after"] = time.time() + (300.0 if fail_cnt >= 10 else 30.0)
                        save_persistent_data()
                        log_event(f"SELL {symbol}: výsledok odoslania neistý/odmietnutý ({sell_res.get('msg')}); clOrdId={client_order_id}. Nový SELL sa neposiela bez overenia.", persist=True)
                        return
            if not okx_order_ack_accepted(sell_res):
                trade["sell_retry_after"] = time.time() + 30.0
                log_event(f"SELL {symbol}: OKX nepotvrdilo objednávku ({sell_res.get('msg')}); pozícia zostáva otvorená.", persist=True)
                return
            ord_id = str(sell_res["data"][0].get("ordId") or "")
            if not ord_id:
                log_event(f"OKX SELL {symbol}: burza nevratila ordId; pozicia zostava otvorena.", persist=True)
                return
            trade["pending_sell_ord_id"] = ord_id
            save_persistent_data()
            details_res = (
                {"code": "0", "msg": "Recovered terminal order", "data": [pending_order_detail]}
                if pending_order_detail is not None
                else await fetch_order_execution_details(symbol, ord_id)
            )
            if details_res.get("code") != "0" or not details_res.get("data"):
                log_event(f"OKX SELL {symbol} ordId={ord_id}: nepodarilo sa nacitat skutocnu exekuciu ({details_res.get('msg')}); pozicia zostava otvorena.", persist=True)
                return

            # Pri čiastočnom fille najprv ukonči zvyšok pôvodnej objednávky.
            # Nový SELL sa nesmie poslať, kým pôvodný order ešte môže vykonávať.
            order_detail = details_res["data"][0]
            order_state = str(order_detail.get("state", "")).lower()
            if order_state in {"live", "partially_filled"}:
                cancel_body = json.dumps({"instId": symbol, "ordId": ord_id})
                cancel_res = await okx_request("POST", "/api/v5/trade/cancel-order", cancel_body)
                if cancel_res.get("code") != "0":
                    trade["pending_sell_ord_id"] = ord_id
                    trade["sell_retry_after"] = time.time() + 5.0
                    save_persistent_data()
                    log_event(
                        f"SELL {symbol} ordId={ord_id}: čiastočne vyplnený order sa nepodarilo zrušiť ({cancel_res.get('msg')}). "
                        f"Ďalší SELL pozastavený, aby sa objednávky neprekrývali.", persist=True,
                    )
                    return
                details_res = await fetch_order_execution_details(symbol, ord_id, retries=4)
                if details_res.get("code") != "0" or not details_res.get("data"):
                    trade["pending_sell_ord_id"] = ord_id
                    trade["sell_retry_after"] = time.time() + 5.0
                    save_persistent_data()
                    log_event(f"SELL {symbol} ordId={ord_id}: po zrušení sa nepodarilo potvrdiť konečný stav; ďalší SELL pozastavený.", persist=True)
                    return
                order_detail = details_res["data"][0]
                if str(order_detail.get("state", "")).lower() in {"live", "partially_filled"}:
                    trade["pending_sell_ord_id"] = ord_id
                    trade["sell_retry_after"] = time.time() + 5.0
                    save_persistent_data()
                    log_event(f"SELL {symbol} ordId={ord_id}: OKX stále hlási aktívny order; ďalší SELL pozastavený.", persist=True)
                    return

            execution = normalize_order_execution(order_detail, "sell", symbol)
            trade.pop("pending_sell_ord_id", None)
            trade.pop("pending_sell_cl_ord_id", None)
            save_persistent_data()
            filled_qty = safe_float(execution.get("accFillSz"), 0.0)
            exit_price = safe_float(execution.get("avgPx"), 0.0)
            if filled_qty <= 0 or exit_price <= 0:
                log_event(f"OKX SELL {symbol} ordId={ord_id}: exekvovane mnozstvo/cena je neplatna; pozicia zostava otvorena.", persist=True)
                return

            sell_fills = await fetch_order_fills_history(symbol, ord_id)
            if sell_fills:
                append_accounting_fills(sell_fills, source=trade.get("source", ""), reason=reason, client_order_id_override=client_order_id)
            else:
                log_event(f"Účtovné fill detaily SELL {symbol} ordId={ord_id} sa zatiaľ nepodarilo načítať; doplní ich automatická OKX synchronizácia.", persist=True)
            if sell_candle_ts:
                LAST_EXECUTED_SELL_CANDLE_TS[coin] = sell_candle_ts

            # Ak burza vrátila čiastočný fill, ponechaj zvyšok pozície otvorený.
            base_fee = abs(safe_float(execution.get("fee"), 0.0)) if str(execution.get("feeCcy", "")).upper() == coin.upper() else 0.0
            remaining_qty = max(0.0, safe_float(trade.get("amount"), 0.0) - filled_qty - base_fee)
            if remaining_qty >= min_sz:
                previous_qty = max(safe_float(trade.get("amount"), 0.0), 1e-12)
                remaining_ratio = min(1.0, remaining_qty / previous_qty)
                trade["amount"] = remaining_qty
                trade["net_base_qty"] = remaining_qty
                invested_quote_remaining = safe_float(trade.get("invested_quote", trade.get("invested_usdc")), 0.0) * remaining_ratio
                entry_fee_quote_remaining = safe_float(trade.get("entry_fee_quote", trade.get("entry_fee_usdc")), 0.0) * remaining_ratio
                trade["invested_quote"] = invested_quote_remaining
                trade["entry_fee_quote"] = entry_fee_quote_remaining
                if str(trade.get("quote_ccy") or symbol.split("-")[-1]).upper() == "USDC":
                    trade["invested_usdc"] = invested_quote_remaining
                    trade["entry_fee_usdc"] = entry_fee_quote_remaining
                trade["sell_retry_after"] = time.time() + 2.0
                save_persistent_data()
                log_event(f"Čiastočný SELL {symbol}: vyplnené {filled_qty:.8f}, zostáva {remaining_qty:.8f} | ordId={ord_id}", persist=True)
                return

            sell_ok = True
            quote_ccy = str(trade.get("quote_ccy") or symbol.split("-")[-1]).upper()
            invested_quote = safe_float(trade.get("invested_quote", trade.get("invested_usdc")), safe_float(trade.get("amount"), 0.0) * safe_float(trade.get("entry_price"), 0.0))
            entry_fee_quote = safe_float(trade.get("entry_fee_quote", trade.get("entry_fee_usdc")), 0.0)
            sell_gross_quote = filled_qty * exit_price
            sell_fee_quote = safe_float(execution.get("quote_fee"), 0.0)
            sell_net_quote = max(0.0, sell_gross_quote - sell_fee_quote)
            gross_pnl_quote = sell_gross_quote - max(0.0, invested_quote - entry_fee_quote)
            pnl_quote = sell_net_quote - invested_quote
            total_fee_quote = entry_fee_quote + sell_fee_quote
            pnl_pct = (pnl_quote / invested_quote * 100.0) if invested_quote > 0 else 0.0
            gross_pnl_pct = (gross_pnl_quote / invested_quote * 100.0) if invested_quote > 0 else 0.0
            result_square = "🟩" if pnl_quote >= 0 else "🟥"

            record_closed_trade(
                symbol,
                pnl_pct,
                pnl_quote,
                reason,
                gross_pnl_pct=gross_pnl_pct,
                gross_pnl_quote=gross_pnl_quote,
                fee_quote=total_fee_quote,
                persist=True,
                quote_ccy=quote_ccy,
                excluded_from_stats=bool(trade.get("partial_fill_unwind")),
            )
            LAST_TRADE_TIME[coin] = time.time()
            AWAITING_FRESH_BUY_AFTER_EXIT[coin] = True
            RSI_WAS_BELOW_BUY_LEVEL[coin] = False
            log_event(
                f"{result_square} Uzavreta pozicia ({reason}) pre {symbol} | Cisty PnL: {pnl_pct:+.2f}% ({pnl_quote:+.4f} {quote_ccy}) | "
                f"SELL fill: {filled_qty:.8f} @ {exit_price:.8f} | Fee: {execution['fee']} {execution['feeCcy']} | "
                f"ordId: {ord_id} | clOrdId: {client_order_id} | UTC: {execution.get('fill_time_utc')}",
                persist=True,
            )
            await asyncio.to_thread(
                send_telegram_msg,
                "\n".join([
                    f"{result_square} <b>UZAVRETA POZICIA ({reason})</b>",
                    f"<b>Par:</b> {symbol}",
                    f"<b>Čistý PnL:</b> {pnl_pct:+.2f}% ({pnl_quote:+.4f} {quote_ccy})",
                    f"<b>SELL fee:</b> {execution['fee']} {execution['feeCcy']}",
                    f"<b>ordId:</b> {ord_id}",
                    f"<b>UTC:</b> {execution.get('fill_time_utc')}",
                ])
            )
        except Exception as e:
            log_event(f"Chyba pri zatvarani {symbol}: {e}")
        finally:
            if sell_ok and coin in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin]
                save_persistent_data()


# ==============================================================================
# SLUCKY NA POZADIE (MONITOR SL + 1% LOCK + TTP + RSI SELL & AUTONOMNY SKENER)
# ==============================================================================

async def positions_exit_monitor_loop():
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(2)
    while True:
        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                mode_lbl = "HA" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORM"
                CURRENT_STAGE = f"STAV: Bot aktivny ({CURRENT_TIMEFRAME}/{mode_lbl} · Max {SETTINGS.get('max_parallel', 4)}x). Cakam na RSI BUY signal..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
            await asyncio.sleep(3)
            continue

        try:
            tf_str = CURRENT_TIMEFRAME.lower()
            use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
            mode_lbl = "HA" if use_ha else "NORM"
            sl_enabled = bool(SETTINGS.get("sl_enabled", True))
            sl_pct = max(0.05, safe_float(SETTINGS.get("sl_pct"), 1.2))
            candle_sl_enabled = bool(SETTINGS.get("candle_sl_enabled", False))
            candle_sl_lookback = max(1, min(3, int(safe_float(SETTINGS.get("candle_sl_lookback"), 2))))
            ttp_enabled = bool(SETTINGS.get("ttp_enabled", True))
            ttp_lock_pct = max(0.05, safe_float(SETTINGS.get("ttp_lock_pct"), 1.0))
            ttp_trail_pct = max(0.05, safe_float(SETTINGS.get("ttp_trail_pct"), 0.35))
            be_enabled = bool(SETTINGS.get("be_enabled", True))
            be_activation_pct = max(0.05, safe_float(SETTINGS.get("be_activation_pct"), 0.6))
            be_reserve_pct = max(0.0, safe_float(SETTINGS.get("be_reserve_pct"), 0.45))
            rsi_sell_exit_enabled = bool(SETTINGS.get("rsi_sell_exit_enabled", True))

            async with trade_lock:
                monitor_coins = list(ACTIVE_TRADES.keys())
            for coin in monitor_coins:
                async with trade_lock:
                    if coin not in ACTIVE_TRADES:
                        continue
                    trade = ACTIVE_TRADES[coin]
                    symbol = trade["market_pair"]

                ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
                current_price = (
                    safe_float(ticker_res["data"][0]["last"])
                    if ticker_res.get("code") == "0" and ticker_res.get("data")
                    else safe_float(trade.get("current_price"), trade["entry_price"])
                )
                if current_price <= 0:
                    continue

                async with trade_lock:
                    if coin not in ACTIVE_TRADES:
                        continue
                    trade = ACTIVE_TRADES[coin]
                    trade["current_price"] = current_price
                    entry_p = safe_float(trade["entry_price"], current_price)
                    prev_highest = safe_float(trade.get("highest_price"), entry_p)
                    highest_p = max(prev_highest, current_price)
                    trade["highest_price"] = highest_p

                    gross_pnl_pct = ((current_price - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
                    quote_ccy = str(trade.get("quote_ccy") or trade.get("market_pair", "").split("-")[-1] or "USDC").upper()
                    invested_quote = safe_float(trade.get("invested_quote", trade.get("invested_usdc")), trade["amount"] * entry_p)
                    curr_val_quote = max(0.0, safe_float(trade.get("net_base_qty", trade.get("amount")), 0.0) * current_price)
                    estimated_entry_fee_q, estimated_exit_fee_q, _ = calc_simulated_fee_metrics(invested_quote, curr_val_quote)
                    actual_entry_fee_q = safe_float(trade.get("entry_fee_quote", trade.get("entry_fee_usdc")), estimated_entry_fee_q)
                    gross_pnl_quote = curr_val_quote - max(0.0, invested_quote - actual_entry_fee_q)
                    total_fee_q = actual_entry_fee_q + estimated_exit_fee_q
                    pnl_quote = gross_pnl_quote - total_fee_q
                    pnl_pct = (pnl_quote / invested_quote * 100.0) if invested_quote > 0 else 0.0

                    trade["est_total_fee_quote"] = total_fee_q
                    trade["est_total_fee_usdc"] = total_fee_q if quote_ccy == "USDC" else 0.0
                    trade["gross_pnl_pct"] = gross_pnl_pct
                    trade["gross_pnl_quote"] = gross_pnl_quote
                    trade["gross_pnl_usdc"] = gross_pnl_quote if quote_ccy == "USDC" else 0.0
                    trade["live_pnl_pct"] = pnl_pct
                    trade["live_pnl_quote"] = pnl_quote
                    trade["live_pnl_usdc"] = pnl_quote if quote_ccy == "USDC" else 0.0

                    ttp_active = bool(trade.get("ttp_active", False))
                    be_active = bool(trade.get("be_active", False))
                    state_changed = highest_p > prev_highest

                    if be_enabled and not be_active and entry_p > 0 and ((highest_p - entry_p) / entry_p * 100.0) >= be_activation_pct:
                        be_active = True
                        trade["be_active"] = True
                        state_changed = True
                        log_event(
                            f"BREAK-EVEN AKTIVOVANY [{symbol}]: zisk dosiahol +{be_activation_pct:.2f}% -> stop {entry_p * (1.0 + be_reserve_pct / 100.0):.8f} (+{be_reserve_pct:.2f}%).",
                            persist=False,
                        )
                    elif not be_enabled and be_active:
                        be_active = False
                        trade["be_active"] = False
                        state_changed = True

                    if ttp_enabled:
                        lock_trigger_price = entry_p * (1.0 + ttp_lock_pct / 100.0)
                        if not ttp_active and highest_p >= lock_trigger_price:
                            ttp_active = True
                            trade["ttp_active"] = True
                            state_changed = True
                            log_event(
                                f"TTP AKTIVOVANY [{symbol}]: Zisk dosiahol +{ttp_lock_pct:.2f}% -> uzamykam minimalne +{ttp_lock_pct:.2f}% ({lock_trigger_price:.4f})",
                                persist=False,
                            )
                    else:
                        if ttp_active:
                            ttp_active = False
                            trade["ttp_active"] = False
                            state_changed = True

                    active_stop_price = 0.0
                    is_candle_sl = False
                    if ttp_enabled and ttp_active:
                        floor_price = entry_p * (1.0 + ttp_lock_pct / 100.0)
                        trail_price = highest_p * (1.0 - ttp_trail_pct / 100.0)
                        active_stop_price = max(floor_price, trail_price)
                    elif be_enabled and be_active:
                        active_stop_price = entry_p * (1.0 + be_reserve_pct / 100.0)
                    elif candle_sl_enabled:
                        saved_stop = safe_float(trade.get("active_stop_price"), 0.0)
                        if bool(trade.get("candle_sl_active", False)) and 0 < saved_stop < entry_p:
                            active_stop_price = saved_stop
                            is_candle_sl = True
                        elif sl_enabled:
                            active_stop_price = entry_p * (1.0 - sl_pct / 100.0)
                    elif sl_enabled:
                        active_stop_price = entry_p * (1.0 - sl_pct / 100.0)

                    prev_stop = safe_float(trade.get("active_stop_price"), 0.0)
                    trade["active_stop_price"] = active_stop_price
                    if abs(active_stop_price - prev_stop) > 1e-9 or state_changed:
                        save_persistent_data()
                if ttp_enabled and ttp_active and active_stop_price > 0 and current_price <= active_stop_price:
                    locked_gain_pct = ((active_stop_price - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
                    rsn = f"TTP Exit (+{locked_gain_pct:.2f}% lock / trail {ttp_trail_pct:.2f}%)"
                    log_event(f"SIGNAL PREDAJA [{symbol}]: {rsn} -> odosielam predaj.")
                    await close_trade_position(coin, rsn)
                    continue

                if not (ttp_enabled and ttp_active) and active_stop_price > 0 and current_price <= active_stop_price:
                    if be_enabled and be_active:
                        rsn = "Break-Even Exit"
                    elif is_candle_sl:
                        lb_used = int(safe_float(trade.get("candle_sl_lookback"), candle_sl_lookback))
                        rsn = f"Knot SL ({lb_used}sv {mode_lbl} @ {active_stop_price:.4f})"
                    elif sl_enabled:
                        rsn = f"Stop-Loss (-{sl_pct:.2f}%)"
                    else:
                        rsn = ""
                    if rsn:
                        log_event(f"SIGNAL PREDAJA [{symbol}]: {rsn} -> odosielam predaj.")
                        await close_trade_position(coin, rsn)
                        continue

                if rsi_sell_exit_enabled:
                    sig = await evaluate_strategy(symbol, bar_tf=tf_str, exit_only_for_active=True)
                    if sig.get("sell", False):
                        sell_rsn = sig.get("sell_reason") or "RSI SELL signal"
                        log_event(f"SIGNAL PREDAJA [{symbol}]: {sell_rsn} -> odosielam predaj.")
                        await close_trade_position(coin, sell_rsn, sell_candle_ts=sig.get("signal_candle_ts", ""))
                        continue

                ttp_tag = f" | TTP LOCK: {active_stop_price:.4f}" if (ttp_enabled and ttp_active) else (f" | BE: {active_stop_price:.4f}" if (be_enabled and be_active) else (f" | SL: {active_stop_price:.4f}" if active_stop_price > 0 else ""))
                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%{ttp_tag})"
                await asyncio.sleep(0.2)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(2)


async def autonomous_scanner_loop():
    await asyncio.sleep(3)
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    log_event(f"Autonomny RSI skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov ({mode_lbl} sviecky · Live OKX -> {OKX_ACCOUNT_MODE} ucet).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 4))

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue
                coin_name = symbol.split("-")[0]
                now_ts = time.time()
                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    continue

                sig = await evaluate_strategy(symbol, bar_tf=tf_str, exit_only_for_active=False)

                async with trade_lock:
                    can_buy_now = IS_BOT_ACTIVE and (len(ACTIVE_TRADES) < max_allowed)
                    already_active = coin_name in ACTIVE_TRADES
                    last_trade_ts = safe_float(LAST_TRADE_TIME.get(coin_name), 0.0)
                if not can_buy_now or already_active:
                    await asyncio.sleep(0.2)
                    continue

                if last_trade_ts and (now_ts - last_trade_ts < safe_float(SETTINGS.get("reentry_cooldown_sec"), 900)):
                    continue

                if sig.get("buy", False):
                    await execute_autonomous_buy(
                        symbol,
                        source="AUTO",
                        signal_candle_ts=sig.get("signal_candle_ts", ""),
                        buy_zone=sig.get("buy_zone", ""),
                        signal_reference_price=sig.get("signal_reference_price", 0.0),
                    )
                elif sig.get("block_reason"):
                    log_block_throttled(symbol, sig["block_reason"], cooldown_sec=180.0)

                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v autonomnom skeneri: {e}")
        await asyncio.sleep(6)


async def top_symbols_updater_loop():
    while True:
        try:
            await update_top_liquid_symbols()
        except Exception as e:
            log_event(f"Chyba v slucke top symbolov: {e}")
        await asyncio.sleep(3600)


async def state_flush_loop():
    """Doplní oneskorené uloženie stavu, ktoré log_event(persist=True) odložil."""
    while True:
        await asyncio.sleep(PERSIST_FLUSH_INTERVAL_SEC)
        try:
            if _STATE_DIRTY:
                save_persistent_data()
        except Exception as exc:
            print(f"[APEX] Chyba flush slučky stavu: {type(exc).__name__}: {exc}", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Reset old APEX-local DEMO records once, then load the clean state.
    prepare_fresh_demo_start()
    # Load local state first; do not wait for remote OKX/Telegram calls before opening the port.
    load_persistent_data()
    if ACTIVE_TRADES:
        log_event(f"Obnovenych {len(ACTIVE_TRADES)} otvorenych pozicii z pamate: {', '.join(ACTIVE_TRADES.keys())}", persist=True)
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    if FRESH_DEMO_START_MS > 0:
        fresh_start_text = datetime.fromtimestamp(
            FRESH_DEMO_START_MS / 1000.0, tz=timezone.utc
        ).isoformat().replace("+00:00", "Z")
        log_event(f"ČISTÝ DEMO ŠTART: nová evidencia a OKX synchronizácia od {fresh_start_text}; historické bill archívy sú vypnuté.", persist=True)
    log_event(f"APEX RSI LONG ENGINE ({len(TOP_LIQUID_SYMBOLS)} symbolov · {CURRENT_TIMEFRAME}/{mode_lbl} · Live market data / {OKX_ACCOUNT_MODE} ucet) spusteny | Stav: {STATE_FILE}", persist=True)

    # The scanner starts immediately with the saved/default symbol list. Refreshing TOP 20
    # happens asynchronously and cannot hold up FastAPI/Render health checks.
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    # Reconcile APEX-tagged OKX fills in the background; do not delay strategy startup.
    accounting_sync_task = asyncio.create_task(accounting_reconciliation_loop())
    telegram_task = asyncio.create_task(asyncio.to_thread(
        send_telegram_msg,
        f"APEX RSI LONG ENGINE ({len(TOP_LIQUID_SYMBOLS)} symbolov · {CURRENT_TIMEFRAME}/{mode_lbl}) spusteny!",
    ))
    flush_task = asyncio.create_task(state_flush_loop())
    tasks = (monitor_task, scanner_task, updater_task, accounting_sync_task, telegram_task, flush_task)
    try:
        yield
    finally:
        save_persistent_data()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def protect_dashboard_and_api(request: Request, call_next):
    # Dashboard remains accessible without login, as in the original version.
    # Keep same-origin validation for state-changing browser requests.
    if request.url.path == "/healthz" or request.url.path == "/api/telegram-webhook":
        return await call_next(request)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin", "").rstrip("/")
        expected_origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
        if not origin or not hmac.compare_digest(origin, expected_origin):
            return JSONResponse({"status": "forbidden", "message": "Cross-origin požiadavka bola zablokovaná."}, status_code=403)
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


# ==============================================================================
# API ENDPOINTY PRE OVLADANIE Z DASHBOARDU A TELEGRAMU
# ==============================================================================

@app.post("/api/telegram-webhook")
async def telegram_webhook(request: Request):
    try:
        secret_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not WEBHOOK_SECRET:
            return JSONResponse({"status": "error", "message": "Telegram webhook secret nie je nakonfigurovaný."}, status_code=503)
        if not hmac.compare_digest(secret_hdr, WEBHOOK_SECRET):
            return JSONResponse({"status": "unauthorized"}, status_code=401)
        if not TELEGRAM_CHAT_ID:
            return JSONResponse({"status": "error", "message": "Telegram chat ID nie je nakonfigurované."}, status_code=503)
        data = await request.json()
        incoming_chat_id = ""
        if "callback_query" in data:
            incoming_chat_id = str(data["callback_query"].get("message", {}).get("chat", {}).get("id", "")).strip()
        elif "message" in data:
            incoming_chat_id = str(data["message"].get("chat", {}).get("id", "")).strip()
        if not incoming_chat_id or incoming_chat_id != TELEGRAM_CHAT_ID:
            return JSONResponse({"status": "forbidden"}, status_code=403)
        if "callback_query" in data:
            cb_data = data["callback_query"].get("data", "")
            await asyncio.to_thread(telegram_answer_callback, str(data["callback_query"].get("id", "")), "OK")
            if cb_data == "sell_now":
                await sell_now()
                await asyncio.to_thread(send_telegram_msg, "Rucny predaj aktivovany z Telegramu!")
            elif cb_data == "toggle_bot":
                await toggle_bot()
    except Exception as e:
        log_event(f"Chyba v Telegram webhooku: {e}")
    return {"status": "ok"}


@app.post("/api/toggle-bot")
async def toggle_bot():
    global IS_BOT_ACTIVE, CURRENT_STAGE
    async with trade_lock:
        IS_BOT_ACTIVE = not IS_BOT_ACTIVE
        active_now = IS_BOT_ACTIVE
        status_str = "aktivny" if active_now else "pozastaveny"
        CURRENT_STAGE = f"STAV: Bot je {status_str}."
    log_event(f"Prepinac bota: {status_str.upper()}", persist=True)
    return JSONResponse({"status": "success", "is_bot_active": active_now})


@app.post("/api/toggle-compounding")
async def toggle_compounding():
    SETTINGS["compounding_enabled"] = not SETTINGS.get("compounding_enabled", False)
    status_str = "ZAPNUTE" if SETTINGS["compounding_enabled"] else "VYPNUTE"
    save_persistent_data()
    log_event(f"Auto-Compounding: {status_str}", persist=True)
    return JSONResponse({"status": "success", "compounding_enabled": SETTINGS["compounding_enabled"]})


@app.post("/api/set-budget/{amount}")
async def set_budget(amount: int):
    if amount in ALLOWED_BUDGET_CAPS:
        SETTINGS["max_budget_cap"] = float(amount)
        save_persistent_data()
        log_event(f"Maximalny rozpocet zmeneny na: {amount} {ACTIVE_BALANCE_CCY}", persist=True)
        return JSONResponse({"status": "success", "max_budget_cap": amount})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota rozpoctu."}, status_code=400)


@app.post("/api/set-parallel/{count}")
async def set_parallel(count: int):
    if count in [1, 2, 3, 4]:
        SETTINGS["max_parallel"] = count
        save_persistent_data()
        log_event(f"Maximalny pocet paralelnych obchodov zmeneny na: {count}", persist=True)
        return JSONResponse({"status": "success", "max_parallel": count})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota."}, status_code=400)


@app.post("/api/set-tf/{tf_val}")
async def set_tf(tf_val: str):
    global CURRENT_TIMEFRAME, MARKET_SCANNER_CACHE
    tf_lower = tf_val.lower()
    if tf_lower in ALLOWED_TIMEFRAMES:
        CURRENT_TIMEFRAME = tf_val.upper()
        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME}", persist=True)
        return JSONResponse({"status": "success", "tf": CURRENT_TIMEFRAME})
    return JSONResponse({"status": "error", "message": "Neplatny casovy ramec."}, status_code=400)


@app.post("/api/update-engine-settings")
async def update_engine_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        p = await request.json()
        SETTINGS["reentry_cooldown_sec"] = max(0, min(86400, int(p.get("reentry_cooldown_sec", SETTINGS["reentry_cooldown_sec"]))))
        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))

        prev_mode = str(SETTINGS.get("candle_type", "normal")).lower()
        req_mode = str(p.get("candle_type", SETTINGS.get("candle_type", "normal"))).lower().strip()
        if req_mode in {"normal", "heikin_ashi"}:
            SETTINGS["candle_type"] = req_mode

        SETTINGS["rsi_enabled"] = bool(p.get("rsi_enabled", SETTINGS["rsi_enabled"]))
        SETTINGS["rsi_len"] = max(2, min(100, int(p.get("rsi_len", SETTINGS["rsi_len"]))))
        SETTINGS["rsi_buy1_enabled"] = bool(p.get("rsi_buy1_enabled", SETTINGS.get("rsi_buy1_enabled", True)))
        SETTINGS["rsi_buy1_level"] = max(5.0, min(100.0, float(p.get("rsi_buy1_level", SETTINGS.get("rsi_buy1_level", 32.0)))))
        SETTINGS["rsi_buy2_enabled"] = bool(p.get("rsi_buy2_enabled", SETTINGS.get("rsi_buy2_enabled", True)))
        SETTINGS["rsi_buy2_level"] = max(5.0, min(100.0, float(p.get("rsi_buy2_level", SETTINGS.get("rsi_buy2_level", 38.0)))))
        SETTINGS["rsi_buy3_enabled"] = bool(p.get("rsi_buy3_enabled", SETTINGS.get("rsi_buy3_enabled", True)))
        SETTINGS["rsi_buy3_level"] = max(5.0, min(100.0, float(p.get("rsi_buy3_level", SETTINGS.get("rsi_buy3_level", 44.0)))))
        SETTINGS["rsi_buy_level"] = SETTINGS["rsi_buy2_level"]
        SETTINGS["rsi_sell_level"] = max(10.0, min(100.0, float(p.get("rsi_sell_level", SETTINGS["rsi_sell_level"]))))
        SETTINGS["rsi_only_confirmed"] = bool(p.get("rsi_only_confirmed", SETTINGS["rsi_only_confirmed"]))
        SETTINGS["rsi_sell_exit_enabled"] = bool(p.get("rsi_sell_exit_enabled", SETTINGS["rsi_sell_exit_enabled"]))
        SETTINGS["require_fresh_buy_after_exit"] = bool(p.get("require_fresh_buy_after_exit", SETTINGS.get("require_fresh_buy_after_exit", True)))
        SETTINGS["rsi_sell_exit_migrated_v2"] = True
        req_smooth_mode = str(p.get("rsi_smooth_mode", p.get("rsi_smooth_type", SETTINGS.get("rsi_smooth_mode", "SMA")))).upper().strip()
        if req_smooth_mode in {"NONE", "EMA", "RMA", "SMA"}:
            SETTINGS["rsi_smooth_mode"] = req_smooth_mode
            SETTINGS["rsi_smooth_type"] = req_smooth_mode if req_smooth_mode != "NONE" else "SMA"
            SETTINGS["rsi_smooth_enabled"] = req_smooth_mode != "NONE"
        SETTINGS["rsi_smooth_len"] = max(1, min(30, int(p.get("rsi_smooth_len", SETTINGS.get("rsi_smooth_len", 3)))))
        SETTINGS["hma_enabled"] = bool(p.get("hma_enabled", SETTINGS.get("hma_enabled", False)))
        valid_ma_types = {"SMA", "EMA", "HMA", "WMA", "TMA", "RMA", "DEMA", "TEMA", "VWMA"}
        req_ma_type = str(p.get("ma_type", SETTINGS.get("ma_type", "HMA"))).upper().strip()
        if req_ma_type in valid_ma_types:
            SETTINGS["ma_type"] = req_ma_type
        SETTINGS["ma_period"] = max(2, min(500, int(p.get("ma_period", SETTINGS.get("ma_period", 65)))))
        SETTINGS["hma_period"] = SETTINGS["ma_period"]
        req_ma_source = str(p.get("ma_source", SETTINGS.get("ma_source", "close"))).lower().strip()
        if req_ma_source in {"open", "high", "low", "close", "hl2", "hlc3", "ohlc4"}:
            SETTINGS["ma_source"] = req_ma_source
        SETTINGS["ma_slope_bars"] = max(1, min(10, int(p.get("ma_slope_bars", SETTINGS.get("ma_slope_bars", 1)))))
        SETTINGS["ma_require_price_pos"] = bool(p.get("ma_require_price_pos", SETTINGS.get("ma_require_price_pos", True)))
        SETTINGS["ma_neutral_zone"] = bool(p.get("ma_neutral_zone", SETTINGS.get("ma_neutral_zone", False)))
        SETTINGS["rsi_15m_filter_enabled"] = bool(p.get("rsi_15m_filter_enabled", SETTINGS.get("rsi_15m_filter_enabled", False)))
        if "operator_notes" in p:
            SETTINGS["operator_notes"] = str(p.get("operator_notes") or "")[:4000]

        SETTINGS["sl_enabled"] = bool(p.get("sl_enabled", SETTINGS["sl_enabled"]))
        SETTINGS["sl_pct"] = max(0.05, min(50.0, float(p.get("sl_pct", SETTINGS["sl_pct"]))))
        SETTINGS["candle_sl_enabled"] = bool(p.get("candle_sl_enabled", SETTINGS.get("candle_sl_enabled", False)))
        SETTINGS["candle_sl_lookback"] = max(1, min(3, int(p.get("candle_sl_lookback", SETTINGS.get("candle_sl_lookback", 2)))))
        SETTINGS["ttp_enabled"] = bool(p.get("ttp_enabled", SETTINGS["ttp_enabled"]))
        SETTINGS["ttp_lock_pct"] = max(0.05, min(50.0, float(p.get("ttp_lock_pct", SETTINGS["ttp_lock_pct"]))))
        SETTINGS["ttp_trail_pct"] = max(0.05, min(25.0, float(p.get("ttp_trail_pct", SETTINGS["ttp_trail_pct"]))))
        SETTINGS["be_enabled"] = bool(p.get("be_enabled", SETTINGS.get("be_enabled", True)))
        SETTINGS["be_activation_pct"] = max(0.05, min(50.0, float(p.get("be_activation_pct", SETTINGS.get("be_activation_pct", 0.6)))))
        SETTINGS["be_reserve_pct"] = max(0.0, min(10.0, float(p.get("be_reserve_pct", SETTINGS.get("be_reserve_pct", 0.45)))))

        if prev_mode != SETTINGS["candle_type"]:
            MARKET_SCANNER_CACHE.clear()

        mode_lbl = "HEIKIN-ASHI" if SETTINGS["candle_type"] == "heikin_ashi" else "NORMALNE"
        b1_lbl = f"{SETTINGS['rsi_buy1_level']}" if SETTINGS["rsi_buy1_enabled"] else "OFF"
        b2_lbl = f"{SETTINGS['rsi_buy2_level']}" if SETTINGS["rsi_buy2_enabled"] else "OFF"
        b3_lbl = f"{SETTINGS['rsi_buy3_level']}" if SETTINGS["rsi_buy3_enabled"] else "OFF"
        csl_lbl = f"{SETTINGS['candle_sl_lookback']}sv ({'ON' if SETTINGS['candle_sl_enabled'] else 'OFF'})"
        save_persistent_data()
        log_event(
            f"Strategia & nastavenia ulozene | Sviecky: {mode_lbl} | RSI({SETTINGS['rsi_len']})/{SETTINGS.get('rsi_smooth_mode', 'NONE')} Buy1>{b1_lbl} / Buy2>{b2_lbl} / Buy3>{b3_lbl} / Sell<{SETTINGS['rsi_sell_level']} | "
            f"Trend MA: {SETTINGS.get('ma_type')}({SETTINGS.get('ma_period')}) {'ON' if SETTINGS.get('hma_enabled') else 'OFF'} "
            f"(Exit: {'ON' if SETTINGS['rsi_sell_exit_enabled'] else 'OFF'}) | SL: {SETTINGS['sl_pct']}% ({'ON' if SETTINGS['sl_enabled'] else 'OFF'}) | Knot SL: {csl_lbl} | "
            f"TTP Lock: {SETTINGS['ttp_lock_pct']}% / Trail: {SETTINGS['ttp_trail_pct']}% ({'ON' if SETTINGS['ttp_enabled'] else 'OFF'})",
            persist=True,
        )
        return JSONResponse({"status": "success", "settings": SETTINGS})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/save-notes")
async def save_operator_notes(request: Request):
    try:
        p = await request.json()
        SETTINGS["operator_notes"] = str(p.get("operator_notes") or "")[:4000]
        save_persistent_data()
        log_event("Poznamky ulozene.", persist=True)
        return JSONResponse({"status": "success", "operator_notes": SETTINGS["operator_notes"]})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/reset-page")
async def api_reset_page():
    global MARKET_SCANNER_CACHE, _BALANCE_CACHE, _BALANCE_429_BACKOFF_UNTIL
    _BALANCE_CACHE.clear()
    _BALANCE_429_BACKOFF_UNTIL = 0.0
    MARKET_SCANNER_CACHE.clear()
    DEMO_REJECTED_COOLDOWN.clear()
    LAST_BLOCK_LOG_TS.clear()
    load_persistent_data()
    await update_top_liquid_symbols()
    balance = await fetch_account_capital("USDC", force_refresh=True)
    log_event(f"RESET STRANKY: Data a zostatok ({balance:.2f} {ACTIVE_BALANCE_CCY}) boli znovu nacitane.", persist=True)
    return JSONResponse({
        "status": "success",
        "balance": round(balance, 2),
        "balance_ccy": ACTIVE_BALANCE_CCY,
    })


def _load_all_archived_accounting_rows() -> list[dict]:
    """Read the complete persistent monthly ledger; in-memory cache is intentionally capped."""
    merged = {}
    try:
        for name in sorted(os.listdir(TAX_ARCHIVE_DIR)):
            if not (name.startswith("APEX_OKX_") and name.endswith(".json")):
                continue
            path = os.path.join(TAX_ARCHIVE_DIR, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                rows = payload.get("trades", []) if isinstance(payload, dict) else []
                for row in rows if isinstance(rows, list) else []:
                    if isinstance(row, dict):
                        merged[_accounting_row_key(row)] = row
            except Exception as exc:
                log_event(f"Export: archív {name} sa nedá prečítať ({exc}).", persist=True)
    except Exception as exc:
        log_event(f"Export: archívny priečinok sa nedá načítať ({exc}).", persist=True)
    for row in ACCOUNTING_LEDGER:
        if isinstance(row, dict):
            merged.setdefault(_accounting_row_key(row), row)
    return sorted(merged.values(), key=lambda x: str(x.get("UTC_Time", "")))


def _build_order_summary_csv(rows: list[dict]) -> str:
    """One audit row per OKX order; never mix these summaries into tax fill rows."""
    grouped = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("OKX_Trade_ID"):
            continue
        key = (str(row.get("account_mode", "")), str(row.get("symbol", "")),
               str(row.get("side", "")).upper(), str(row.get("OKX_Order_ID", "")))
        if not key[-1]:
            continue
        item = grouped.setdefault(key, {
            "Account_Mode": key[0], "Asset": key[1], "Side": key[2], "OKX_Order_ID": key[3],
            "Fill_Count": 0, "Quantity": 0.0, "Quote_Value": 0.0, "Fee_By_Currency": {},
            "First_Fill_UTC": "", "Last_Fill_UTC": "", "Trade_IDs": [],
        })
        qty = safe_float(row.get("quantity"), 0.0)
        item["Fill_Count"] += 1
        item["Quantity"] += qty
        item["Quote_Value"] += safe_float(row.get("gross_quote_value"), qty * safe_float(row.get("price"), 0.0))
        fee_ccy = str(row.get("fee_ccy") or "UNKNOWN")
        item["Fee_By_Currency"][fee_ccy] = item["Fee_By_Currency"].get(fee_ccy, 0.0) + safe_float(row.get("fee"), 0.0)
        ts = str(row.get("UTC_Time", ""))
        item["First_Fill_UTC"] = min(filter(None, [item["First_Fill_UTC"], ts]), default=ts)
        item["Last_Fill_UTC"] = max(item["Last_Fill_UTC"], ts)
        item["Trade_IDs"].append(str(row.get("OKX_Trade_ID", "")))
    out = io.StringIO(newline="")
    fields = ["Account_Mode", "Asset", "Side", "OKX_Order_ID", "Fill_Count", "Quantity", "Weighted_Average_Price", "Quote_Value", "Fees_By_Currency", "First_Fill_UTC", "Last_Fill_UTC", "Trade_IDs"]
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    for item in sorted(grouped.values(), key=lambda x: (x["First_Fill_UTC"], x["OKX_Order_ID"])):
        item["Weighted_Average_Price"] = item["Quote_Value"] / item["Quantity"] if item["Quantity"] else 0.0
        item["Fees_By_Currency"] = "; ".join(f"{ccy}:{amount:.12g}" for ccy, amount in sorted(item["Fee_By_Currency"].items()))
        item["Trade_IDs"] = ";".join(item["Trade_IDs"])
        writer.writerow({k: item.get(k, "") for k in fields})
    return "\ufeff" + out.getvalue()


@app.get("/api/export-tax-orders-csv")
async def export_tax_orders_csv():
    rows = _load_all_archived_accounting_rows()
    content = _build_order_summary_csv(rows)
    filename = f"apex_okx_order_summaries_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}Z.csv"
    return PlainTextResponse(content=content, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/tax-sync-status")
async def tax_sync_status():
    state = _load_historical_archive_state()
    expected = _historical_quarters_until_now()
    completed = set(str(x) for x in state.get("completed", []) if x)
    return JSONResponse({
        "status": "success",
        "account_mode": OKX_ACCOUNT_MODE,
        "recent_spot_fill_sync": "fills-history (last 3 months), with 7-day rolling overlap after initial sync",
        "historical_bills_archive": {
            "completed_quarters": len(completed),
            "expected_quarters": len(expected),
            "missing_quarters": [q for q in expected if q not in completed],
            "currently_requested": state.get("requested_quarter") or None,
            "all_quarters_complete": bool(expected) and all(q in completed for q in expected),
        },
        "fill_rows_in_memory": len(ACCOUNTING_LEDGER),
        "movement_rows_in_memory": len(ACCOUNTING_MOVEMENTS),
        "archive_directory": TAX_ARCHIVE_DIR,
        "important_note": "Quarterly OKX bill archives are retained as raw source records. They are promoted to individual tax fill rows only when the archive explicitly contains side, tradeId, ordId, fillSz and fillPx; raw bill rows are not silently guessed into BUY/SELL trades.",
    })


@app.get("/api/export-tax-csv")
async def export_tax_csv():
    """Export all BUY/SELL fill rows from every persistent monthly archive."""
    csv_content = _build_tax_csv_content(_load_all_archived_accounting_rows())
    filename = f"apex_blockpit_accounting_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}Z.csv"
    return PlainTextResponse(
        content=csv_content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/tax-archives")
async def list_tax_archives():
    """List available monthly CSV archives stored on the persistent data volume."""
    archives = []
    try:
        os.makedirs(TAX_ARCHIVE_DIR, exist_ok=True)
        for name in sorted(os.listdir(TAX_ARCHIVE_DIR), reverse=True):
            if name.startswith("APEX_OKX_") and name.endswith(".csv"):
                month = name[len("APEX_OKX_"):-len(".csv")]
                path = os.path.join(TAX_ARCHIVE_DIR, name)
                archives.append({"month": month, "kind": "trades", "size_bytes": os.path.getsize(path)})
            elif name.startswith("APEX_MOVEMENTS_") and name.endswith(".csv"):
                month = name[len("APEX_MOVEMENTS_"):-len(".csv")]
                path = os.path.join(TAX_ARCHIVE_DIR, name)
                archives.append({"month": month, "kind": "movements", "size_bytes": os.path.getsize(path)})
            elif name.startswith("APEX_OKX_BILLS_") and name.endswith(".csv"):
                quarter = name[len("APEX_OKX_BILLS_"):-len(".csv")]
                path = os.path.join(TAX_ARCHIVE_DIR, name)
                archives.append({"month": quarter, "kind": "raw_bills", "size_bytes": os.path.getsize(path)})
    except Exception as exc:
        return JSONResponse({"status": "error", "message": str(exc), "archives": []}, status_code=500)
    return JSONResponse({"status": "success", "archive_dir": TAX_ARCHIVE_DIR, "archives": archives})


@app.get("/api/tax-bill-archives/{quarter}")
async def download_quarterly_bill_archive(quarter: str):
    """Download the original quarterly OKX bills CSV for independent audit."""
    if not __import__("re").fullmatch(r"20\d{2}-Q[1-4]", quarter):
        return JSONResponse({"status": "error", "message": "Neplatný formát štvrťroka YYYY-Qn."}, status_code=400)
    filename = f"APEX_OKX_BILLS_{quarter.replace('-', '_')}.csv"
    path = os.path.join(TAX_ARCHIVE_DIR, filename)
    if not os.path.isfile(path):
        return JSONResponse({"status": "error", "message": "Štvrťročný OKX archív zatiaľ nie je dostupný."}, status_code=404)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return PlainTextResponse(content=content, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/tax-archives/{month}")
async def download_monthly_tax_archive(month: str, kind: str = "trades"):
    """Download a previously persisted monthly CSV archive."""
    if len(month) != 7 or month[4] != "-" or not (month[:4] + month[5:]).isdigit():
        return JSONResponse({"status": "error", "message": "Neplatný formát mesiaca YYYY-MM."}, status_code=400)
    if kind == "movements":
        filename = f"APEX_MOVEMENTS_{month}.csv"
    else:
        filename = f"APEX_OKX_{month}.csv"
    path = os.path.join(TAX_ARCHIVE_DIR, filename)
    if not os.path.isfile(path):
        return JSONResponse({"status": "error", "message": "Mesačný archív neexistuje."}, status_code=404)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return PlainTextResponse(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/movement-archives")
async def list_movement_archives():
    archives = []
    try:
        os.makedirs(TAX_ARCHIVE_DIR, exist_ok=True)
        for name in sorted(os.listdir(TAX_ARCHIVE_DIR), reverse=True):
            if name.startswith("APEX_MOVEMENTS_") and name.endswith(".csv"):
                month = name[len("APEX_MOVEMENTS_"):-len(".csv")]
                path = os.path.join(TAX_ARCHIVE_DIR, name)
                archives.append({"month": month, "filename": name, "size_bytes": os.path.getsize(path)})
    except Exception as exc:
        return JSONResponse({"status": "error", "message": str(exc), "archives": []}, status_code=500)
    return JSONResponse({"status": "success", "archives": archives})


@app.get("/api/movement-archives/{month}")
async def download_movement_archive(month: str):
    if len(month) != 7 or month[4] != "-" or not (month[:4] + month[5:]).isdigit():
        return JSONResponse({"status": "error", "message": "Neplatný formát mesiaca YYYY-MM."}, status_code=400)
    filename = f"APEX_MOVEMENTS_{month}.csv"
    path = os.path.join(TAX_ARCHIVE_DIR, filename)
    if not os.path.isfile(path):
        return JSONResponse({"status": "error", "message": "Archív pohybov neexistuje."}, status_code=404)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return PlainTextResponse(content=content, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/download-logs-24h")
async def download_logs_24h():
    _prune_old_logs()
    now_dt = get_sk_now()
    stats = calculate_stats()
    source_entries = SYSTEM_LOG_24H_ENTRIES if SYSTEM_LOG_24H_ENTRIES else SYSTEM_LOG_ENTRIES
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    b1_lbl = f"{SETTINGS.get('rsi_buy1_level', 32.0)}" if SETTINGS.get("rsi_buy1_enabled", True) else "OFF"
    b2_lbl = f"{SETTINGS.get('rsi_buy2_level', 38.0)}" if SETTINGS.get("rsi_buy2_enabled", True) else "OFF"
    b3_lbl = f"{SETTINGS.get('rsi_buy3_level', 44.0)}" if SETTINGS.get("rsi_buy3_enabled", True) else "OFF"

    header_lines = [
        "======================================================================",
        "APEX RSI LONG ENGINE — EXPORT LOGOV (POSLEDNYCH 24 HODIN)",
        f"Vygenerovane: {now_dt.strftime('%Y-%m-%d %H:%M:%S')} (Europe/Bratislava)",
        f"Stav motora: {'ACTIVE' if IS_BOT_ACTIVE else 'PAUSED'} | TF: {CURRENT_TIMEFRAME} | Sviecky: {mode_lbl} | Zostatok: {safe_float((_BALANCE_CACHE.get(str(ACTIVE_BALANCE_CCY).upper()) or (0, 0.0, ACTIVE_BALANCE_CCY))[1], 0.0):.2f} {ACTIVE_BALANCE_CCY}",
        f"Statistiky: USDC obchodov={stats['total_trades']} ({stats['wins']}W/{stats['losses']}L) | WinRate={stats['win_rate']}% | Net PnL={stats['total_pnl']:+.2f} USDC",
        f"Nastavenia: Sviecky={mode_lbl} | RSI({SETTINGS['rsi_len']}) Buy1>{b1_lbl} / Buy2>{b2_lbl} / Buy3>{b3_lbl} / Sell<{SETTINGS['rsi_sell_level']} (SellExit={'ON' if SETTINGS['rsi_sell_exit_enabled'] else 'OFF'}) | SL={SETTINGS['sl_pct']}% ({'ON' if SETTINGS['sl_enabled'] else 'OFF'}) | Knot SL={SETTINGS.get('candle_sl_lookback', 2)}sv ({'ON' if SETTINGS.get('candle_sl_enabled', False) else 'OFF'}) | TTP Lock={SETTINGS['ttp_lock_pct']}% / Trail={SETTINGS['ttp_trail_pct']}% ({'ON' if SETTINGS['ttp_enabled'] else 'OFF'})",
        f"Pocet zaznamov za 24h: {len(source_entries)}",
        "======================================================================",
        "",
    ]

    log_lines = []
    for entry in source_entries:
        dt_prefix = entry.get("datetime") or entry.get("time") or ""
        cat = entry.get("category", "INFO")
        sym = entry.get("symbol", "SYS")
        msg = entry.get("message") or entry.get("line") or ""
        log_lines.append(f"[{dt_prefix}] [{cat:<5}] [{sym:<9}] {msg}")

    if not log_lines:
        log_lines.append("Zatial nie su zaznamenane ziadne logy za poslednych 24 hodin.")

    body_text = "\n".join(header_lines + log_lines) + "\n"
    filename = f"apex_logy_24h_{now_dt.strftime('%Y-%m-%d_%H-%M')}.txt"
    return PlainTextResponse(
        content=body_text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/clear-stuck-trades")
async def api_clear_stuck_trades():
    """Clear only stale local entries after OKX confirms no coin balance/order remains."""
    async with trade_lock:
        if PENDING_BUY_ORDERS:
            return JSONResponse({
                "status": "blocked",
                "message": "Existujú nevyhodnotené BUY objednávky. Najprv ich treba zosúladiť s OKX.",
                "pending_buys": list(PENDING_BUY_ORDERS.keys()),
            }, status_code=409)

        checked = []
        for coin, trade in list(ACTIVE_TRADES.items()):
            symbol = str(trade.get("market_pair") or "")
            if not symbol or "-" not in symbol:
                return JSONResponse({"status": "blocked", "message": f"Neplatný symbol pri pozícii {coin}; stav nebol zmenený."}, status_code=409)
            snapshot = await fetch_coin_balance_snapshot(coin)
            if snapshot is None:
                return JSONResponse({"status": "blocked", "message": f"Nepodarilo sa overiť zostatok {coin} na OKX; stav nebol zmenený."}, status_code=503)
            if any(safe_float(snapshot.get(k), 0.0) > 1e-10 for k in ("avail", "frozen", "order_frozen", "cash")):
                return JSONResponse({
                    "status": "blocked",
                    "message": f"Na OKX stále existuje zostatok {coin}. Pozícia sa nesmie vymazať.",
                    "balance": snapshot,
                }, status_code=409)
            pending_path = "/api/v5/trade/orders-pending?" + urllib.parse.urlencode({"instType": "SPOT", "instId": symbol})
            pending = await okx_request("GET", pending_path)
            if pending.get("code") != "0":
                return JSONResponse({"status": "blocked", "message": f"Nepodarilo sa overiť otvorené objednávky {symbol}; stav nebol zmenený."}, status_code=503)
            if pending.get("data"):
                return JSONResponse({"status": "blocked", "message": f"Na OKX sú stále otvorené objednávky pre {symbol}; stav nebol zmenený."}, status_code=409)
            checked.append(coin)

        cnt = len(checked)
        for coin in checked:
            ACTIVE_TRADES.pop(coin, None)
        save_persistent_data()
        if not STATE_PERSISTENCE_OK:
            return JSONResponse({"status": "error", "message": "Zmenu sa nepodarilo bezpečne uložiť na disk."}, status_code=500)
        log_event(f"Vymazané iba zosúladené lokálne záznamy pozícií ({cnt}x); OKX potvrdil nulový zostatok a žiadne otvorené objednávky.", persist=True)
        return JSONResponse({"status": "success", "cleared": cnt, "verified": checked})


@app.post("/api/clear-history")
async def api_clear_history():
    async with trade_lock:
        cnt = len(CLOSED_TRADES_HISTORY)
        CLOSED_TRADES_HISTORY.clear()
        save_persistent_data()
        log_event(f"Vycistena historia obchodov ({cnt} zaznamov).", persist=True)
        return JSONResponse({"status": "success", "cleared": cnt})


@app.post("/api/clear-logs")
async def api_clear_logs():
    global LAST_LOG_PRUNE_STR
    # A true log reset clears both the visible short window and the 24-hour export/count.
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOG_24H_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_LOG_PRUNE_STR = get_sk_time_str()
    save_persistent_data()
    # Do not create a replacement record inside the just-cleared 24-hour log window.
    return JSONResponse({"status": "success", "cleared": True, "logs_24h_count": 0})


@app.post("/api/manual-buy/{coin}")
async def manual_buy(coin: str):
    coin_upper = coin.upper().strip()
    if not coin_upper or not coin_upper.isalnum() or len(coin_upper) > 15:
        return JSONResponse({"status": "error", "message": "Zadaj platny nazov mince."}, status_code=400)
    okx_symbol = f"{coin_upper}-USDC"
    if okx_symbol in EXCLUDED_SYMBOLS:
        return JSONResponse({"status": "error", "message": f"Par {okx_symbol} je vyluceny."}, status_code=400)
    # Rýchla predkontrola; rozhodujúca kontrola limitu beží v execute_autonomous_buy pod trade_lock.
    if coin_upper in ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": f"Pozicia {okx_symbol} uz je otvorena."}, status_code=409)
    if len(ACTIVE_TRADES) >= int(SETTINGS.get("max_parallel", 4)):
        return JSONResponse({"status": "error", "message": "Dosiahnuty limit paralelnych pozicii."}, status_code=409)
    await execute_autonomous_buy(okx_symbol, source="MANUAL")
    if coin_upper in ACTIVE_TRADES:
        return JSONResponse({"status": "success", "symbol": okx_symbol})
    return JSONResponse({"status": "error", "message": f"Nakup {okx_symbol} sa nepodarilo vykonat (pozri logy)."}, status_code=502)


@app.post("/api/sell-coin/{coin}")
async def sell_single_coin(coin: str):
    coin_upper = coin.upper().strip()
    async with trade_lock:
        trade = ACTIVE_TRADES.get(coin_upper)
        symbol = trade.get("market_pair") if trade else None
    if not symbol:
        return JSONResponse({"status": "error", "message": f"Pozicia {coin_upper} nie je otvorena."}, status_code=404)
    await close_trade_position(coin_upper, f"Rucny predaj ({symbol})")
    return JSONResponse({"status": "success", "sold": symbol})


@app.post("/api/sell-now")
async def sell_now():
    async with trade_lock:
        coins = list(ACTIVE_TRADES.keys())
    if not coins:
        return JSONResponse({"status": "error", "message": "Ziadna aktivna pozicia na predaj."}, status_code=409)
    sold = []
    for coin in coins:
        async with trade_lock:
            trade = ACTIVE_TRADES.get(coin)
            symbol = trade.get("market_pair") if trade else None
        if not symbol:
            continue
        await close_trade_position(coin, "Rucny okamzity predaj (Emergency)")
        sold.append(symbol)
    return JSONResponse({"status": "success", "sold": sold})


HTML_TEMPLATE_CONTENT = r"""<!DOCTYPE html>
<html lang="sk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
    <title>ALGO_TRADING // APEX ENGINE</title>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-canvas: #F5F4F0;
            --bg-surface: #FFFFFF;
            --bg-subtle: #ECEAE4;
            --border-line: #D8D4CA;
            --border-strong: #9E998E;

            --text-main: #141413;
            --text-muted: #5C5952;
            --text-faint: #8A867C;

            --accent-orange: #FF6B00;
            --accent-orange-bg: rgba(255, 107, 0, 0.12);
            --accent-green: #00C853;
            --accent-green-bright: #00E65B;
            --accent-green-bg: rgba(0, 230, 91, 0.16);
            --accent-red: #FF1F1F;
            --accent-red-bg: rgba(255, 31, 31, 0.12);

            --font-sans: "Inter", -apple-system, sans-serif;
            --font-mono: "JetBrains Mono", monospace;
        }

        [data-theme="dark"] {
            --bg-canvas: #10100F;
            --bg-surface: #181816;
            --bg-subtle: #22221F;
            --border-line: #30302B;
            --border-strong: #55544C;

            --text-main: #F3F2EE;
            --text-muted: #A3A096;
            --text-faint: #6E6C64;

            --accent-orange: #FF7A1A;
            --accent-orange-bg: rgba(255, 122, 26, 0.16);
            --accent-green: #00FF66;
            --accent-green-bright: #00FF66;
            --accent-green-bg: rgba(0, 255, 102, 0.14);
            --accent-red: #FF3333;
            --accent-red-bg: rgba(255, 51, 51, 0.15);
        }

        * { box-sizing: border-box; margin: 0; padding: 0; }

        body {
            background-color: var(--bg-canvas);
            color: var(--text-main);
            font-family: var(--font-sans);
            line-height: 1.45;
            padding: 20px 18px 56px;
            transition: background-color 0.18s ease, color 0.18s ease;
            -webkit-font-smoothing: antialiased;
        }

        .container {
            max-width: 1280px;
            width: 100%;
            margin: 0 auto;
            display: flex;
            flex-direction: column;
            gap: 18px;
        }

        .header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 16px 20px;
            background: var(--bg-surface);
            border: 1px solid var(--border-line);
            border-radius: 6px;
            flex-wrap: wrap;
            gap: 14px;
        }

        .brand-wrap {
            display: flex;
            flex-direction: column;
            gap: 4px;
        }

        .brand-title {
            font-family: var(--font-mono);
            font-size: 1.08rem;
            font-weight: 700;
            letter-spacing: 0.04em;
            color: var(--text-main);
            display: flex;
            align-items: center;
            gap: 10px;
        }

        .brand-badge {
            background: var(--accent-orange);
            color: #FFFFFF;
            font-size: 0.65rem;
            font-weight: 700;
            padding: 2px 7px;
            border-radius: 3px;
            letter-spacing: 0.06em;
        }

        .brand-sub {
            font-family: var(--font-mono);
            font-size: 0.7rem;
            color: var(--text-muted);
            display: flex;
            gap: 14px;
            flex-wrap: wrap;
        }

        .brand-sub span b {
            color: var(--text-main);
            font-weight: 700;
        }

        .actions {
            display: flex;
            align-items: center;
            gap: 7px;
            flex-wrap: wrap;
        }

        .btn {
            background: var(--bg-surface);
            border: 1px solid var(--border-line);
            color: var(--text-main);
            font-family: var(--font-mono);
            font-size: 0.7rem;
            font-weight: 600;
            padding: 6px 12px;
            border-radius: 4px;
            cursor: pointer;
            transition: all 0.14s ease;
            letter-spacing: 0.02em;
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 5px;
        }

        .btn:hover {
            border-color: var(--border-strong);
            background: var(--bg-subtle);
        }

        .btn-orange {
            background: var(--accent-orange);
            border-color: var(--accent-orange);
            color: #FFFFFF;
        }

        .btn-orange:hover {
            filter: brightness(1.06);
            background: var(--accent-orange);
            color: #FFFFFF;
        }

        .btn-green {
            background: var(--accent-green-bright);
            border-color: var(--accent-green-bright);
            color: #091A0E;
            font-weight: 700;
        }

        .btn-green:hover {
            filter: brightness(1.04);
            background: var(--accent-green-bright);
            color: #091A0E;
        }

        .btn-red {
            background: var(--accent-red);
            border-color: var(--accent-red);
            color: #FFFFFF;
            font-weight: 700;
        }

        .btn-red:hover:not(:disabled) {
            filter: brightness(1.06);
            background: var(--accent-red);
            color: #FFFFFF;
        }

        .btn-red:disabled {
            opacity: 0.32;
            cursor: not-allowed;
        }

        .btn-sm {
            padding: 4px 9px;
            font-size: 0.66rem;
        }

        .buy-inline {
            display: inline-flex;
            border: 1px solid var(--border-line);
            border-radius: 4px;
            overflow: hidden;
            background: var(--bg-canvas);
        }

        .buy-inline input {
            background: transparent;
            border: none;
            color: var(--text-main);
            font-family: var(--font-mono);
            font-size: 0.7rem;
            font-weight: 600;
            padding: 5px 8px;
            width: 62px;
            outline: none;
            text-transform: uppercase;
        }

        .buy-inline button {
            border: none;
            border-radius: 0;
        }

        .ribbon {
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
            padding: 10px 16px;
            background: var(--bg-surface);
            border: 1px solid var(--border-line);
            border-radius: 6px;
        }

        .ribbon-group {
            display: flex;
            align-items: center;
            gap: 5px;
            flex-wrap: wrap;
        }

        .ribbon-label {
            font-family: var(--font-mono);
            font-size: 0.65rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: var(--text-muted);
            margin-right: 4px;
        }

        .status-line {
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 10px;
            font-family: var(--font-mono);
            font-size: 0.72rem;
            padding: 9px 16px;
            background: var(--bg-surface);
            border: 1px solid var(--border-line);
            border-left: 4px solid var(--accent-orange);
            border-radius: 6px;
        }

        .status-left {
            display: flex;
            align-items: center;
            gap: 9px;
            font-weight: 600;
        }

        .pulse-dot {
            display: inline-block;
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: var(--accent-green-bright);
            box-shadow: 0 0 8px var(--accent-green-bright);
            flex-shrink: 0;
        }

        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 12px;
        }

        .kpi-item {
            padding: 15px 18px;
            background: var(--bg-surface);
            border: 1px solid var(--border-line);
            border-radius: 6px;
        }

        .kpi-label {
            font-family: var(--font-mono);
            font-size: 0.64rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: var(--text-muted);
        }

        .kpi-val {
            font-family: var(--font-mono);
            font-size: 1.42rem;
            font-weight: 700;
            margin-top: 5px;
            color: var(--text-main);
        }

        .kpi-sub {
            font-family: var(--font-mono);
            font-size: 0.66rem;
            color: var(--text-faint);
            margin-top: 3px;
        }

        .section {
            display: flex;
            flex-direction: column;
            gap: 8px;
        }

        .section-head {
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 8px;
        }

        .section-title {
            font-family: var(--font-mono);
            font-size: 0.82rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--text-main);
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .section-dot {
            width: 7px;
            height: 7px;
            border-radius: 2px;
            background: var(--accent-orange);
            display: inline-block;
        }

        .panel {
            background: var(--bg-surface);
            border: 1px solid var(--border-line);
            border-radius: 6px;
            overflow: hidden;
        }

        .settings-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 12px;
            padding: 12px 16px;
            border-bottom: 1px solid var(--border-line);
        }

        .settings-row:last-child {
            border-bottom: none;
        }

        .settings-cat {
            font-family: var(--font-mono);
            font-size: 0.68rem;
            font-weight: 700;
            color: var(--accent-orange);
            min-width: 165px;
        }

        .fields {
            display: flex;
            align-items: center;
            gap: 16px;
            flex-wrap: wrap;
            flex: 1;
            font-size: 0.74rem;
            color: var(--text-main);
        }

        .field {
            display: flex;
            align-items: center;
            gap: 6px;
        }

        .input-num, .select-ctl {
            background: var(--bg-canvas);
            border: 1px solid var(--border-line);
            color: var(--text-main);
            font-family: var(--font-mono);
            font-size: 0.72rem;
            font-weight: 600;
            padding: 4px 7px;
            border-radius: 4px;
        }

        .input-num {
            width: 68px;
            text-align: right;
        }

        .input-num:focus, .select-ctl:focus, .notes-area:focus {
            outline: none;
            border-color: var(--accent-orange);
        }

        .notes-area {
            width: 100%;
            min-height: 76px;
            resize: vertical;
            background: var(--bg-canvas);
            border: 1px solid var(--border-line);
            color: var(--text-main);
            font-family: var(--font-mono);
            font-size: 0.72rem;
            line-height: 1.45;
            padding: 8px 10px;
            border-radius: 4px;
        }

        input[type="checkbox"] {
            accent-color: var(--accent-orange);
            width: 14px;
            height: 14px;
            cursor: pointer;
        }

        .table-scroll {
            max-height: 290px;
            overflow-y: auto;
        }

        table {
            width: 100%;
            border-collapse: collapse;
            font-family: var(--font-mono);
            font-size: 0.72rem;
        }

        th {
            text-align: left;
            font-size: 0.62rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: var(--text-muted);
            padding: 10px 14px;
            border-bottom: 1px solid var(--border-line);
            background: var(--bg-subtle);
            position: sticky;
            top: 0;
        }

        td {
            padding: 10px 14px;
            border-bottom: 1px solid var(--border-line);
            color: var(--text-main);
        }

        tr:last-child td {
            border-bottom: none;
        }

        tr:hover td {
            background: var(--bg-subtle);
        }

        .tag {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 3px;
            font-size: 0.66rem;
            font-weight: 700;
        }

        .tag-green { background: var(--accent-green-bright); color: #091A0E; }
        .tag-red { background: var(--accent-red); color: #FFFFFF; }
        .tag-orange { background: var(--accent-orange); color: #FFFFFF; }
        .tag-muted { background: var(--bg-subtle); color: var(--text-muted); }

        .text-green { color: var(--accent-green); font-weight: 700; }
        .text-red { color: var(--accent-red); font-weight: 700; }
        .text-orange { color: var(--accent-orange); font-weight: 700; }
        .text-muted { color: var(--text-muted); }

        .logs {
            padding: 12px 16px;
            font-family: var(--font-mono);
            font-size: 0.7rem;
            color: var(--text-main);
            display: flex;
            flex-direction: column;
            gap: 5px;
            height: 210px;
            overflow-y: auto;
        }

        .toast-container {
            position: fixed;
            right: 18px;
            bottom: 18px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            z-index: 1000;
        }

        .toast {
            background: var(--text-main);
            color: var(--bg-surface);
            font-family: var(--font-mono);
            font-size: 0.7rem;
            font-weight: 600;
            padding: 9px 14px;
            border-radius: 4px;
            border-left: 4px solid var(--accent-orange);
        }

        @media (max-width: 900px) {
            .kpi-grid { grid-template-columns: repeat(2, 1fr); }
        }
        @media (max-width: 550px) {
            .kpi-grid { grid-template-columns: 1fr; }
        }
    </style>
</head>
<body>
    <div class="container">
        <header class="header">
            <div class="brand-wrap">
                <div class="brand-title">
                    <span>ALGO_TRADING // APEX ENGINE</span>
                    <span class="brand-badge" id="header-candle-badge">{% if SETTINGS.candle_type == 'heikin_ashi' %}HEIKIN-ASHI{% else %}NORMÁLNE{% endif %}</span>
                </div>
                <div class="brand-sub">
                    <span>ÚČET: <b id="header-account-mode">{{ "DEMO" if OKX_ACCOUNT_MODE == "DEMO" else "LIVE" }}</b></span>
                    <span>ZOSTATOK: <b id="header-balance">-- USDC</b></span>
                    <span>DATA: <b>OKX LIVE</b></span>
                    <span>TF: <b id="header-tf">{{ CURRENT_TIMEFRAME }}</b></span>
                    <span>SVIEČKY: <b id="header-candle-type">{% if SETTINGS.candle_type == 'heikin_ashi' %}HA{% else %}NORM{% endif %}</b></span>
                    <span>PARALELNE: <b id="header-parallel">{{ SETTINGS.max_parallel }}x</b></span>
                    <span>MAX ROZPOCET: <b id="header-budget">{{ SETTINGS.max_budget_cap|int }} USDC</b></span>
                </div>
            </div>

            <div class="actions">
                <button class="btn" id="theme-btn" onclick="toggleTheme()">REŽIM: SVETLÝ</button>
                <a class="btn" href="/api/download-logs-24h" download>STIAHNUŤ LOGY 24H</a>
                <button class="btn" onclick="resetPageFull()">RESET STRÁNKY</button>
                <div class="buy-inline">
                    <input type="text" id="custom-coin" placeholder="SOL">
                    <button class="btn btn-green" onclick="manualBuyCustom()">BUY</button>
                </div>
                <button id="compounding-btn" class="btn {% if SETTINGS.compounding_enabled %}btn-orange{% endif %}" onclick="toggleCompounding()">COMPOUND: {% if SETTINGS.compounding_enabled %}ON{% else %}OFF{% endif %}</button>
                <button id="bot-btn" class="btn {% if IS_BOT_ACTIVE %}btn-green{% endif %}" onclick="toggleBot()">{% if IS_BOT_ACTIVE %}ACTIVE{% else %}PAUSED{% endif %}</button>
                <button id="sell-btn" class="btn btn-red" onclick="sellNow()" disabled>SELL ALL</button>
            </div>
        </header>

        <div class="ribbon">
            <div class="ribbon-group">
                <span class="ribbon-label">TF</span>
                <button class="tf-btn btn btn-sm" data-tf="3M" onclick="setTf('3m')">3M</button>
                <button class="tf-btn btn btn-sm" data-tf="5M" onclick="setTf('5m')">5M</button>
                <button class="tf-btn btn btn-sm" data-tf="8M" onclick="setTf('8m')">8M</button>
                <button class="tf-btn btn btn-sm" data-tf="15M" onclick="setTf('15m')">15M</button>
                <button class="tf-btn btn btn-sm" data-tf="30M" onclick="setTf('30m')">30M</button>
                <button class="tf-btn btn btn-sm" data-tf="1H" onclick="setTf('1h')">1H</button>
                <button class="tf-btn btn btn-sm" data-tf="4H" onclick="setTf('4h')">4H</button>
            </div>
            <div class="ribbon-group">
                <span class="ribbon-label">Paralelne</span>
                <button class="parallel-btn btn btn-sm" data-val="1" onclick="setParallel(1)">1x</button>
                <button class="parallel-btn btn btn-sm" data-val="2" onclick="setParallel(2)">2x</button>
                <button class="parallel-btn btn btn-sm" data-val="3" onclick="setParallel(3)">3x</button>
                <button class="parallel-btn btn btn-sm" data-val="4" onclick="setParallel(4)">4x</button>
            </div>
            <div class="ribbon-group">
                <span class="ribbon-label">Rozpocet</span>
                <button class="budget-btn btn btn-sm" data-val="500" onclick="setBudget(500)">500</button>
                <button class="budget-btn btn btn-sm" data-val="1000" onclick="setBudget(1000)">1K</button>
                <button class="budget-btn btn btn-sm" data-val="2000" onclick="setBudget(2000)">2K</button>
                <button class="budget-btn btn btn-sm" data-val="5000" onclick="setBudget(5000)">5K</button>
            </div>
        </div>

        <div class="status-line">
            <div class="status-left">
                <span class="pulse-dot"></span>
                <span id="current-stage" class="text-orange">{{ CURRENT_STAGE }}</span>
            </div>
            <span id="last-update-tag" class="text-muted">Aktualizacia: --:--:--</span>
        </div>

        <section class="kpi-grid">
            <div class="kpi-item">
                <div class="kpi-label">Win Rate</div>
                <div class="kpi-val" id="stat-winrate">0.0%</div>
                <div class="kpi-sub">Uspesnost obchodov</div>
            </div>
            <div class="kpi-item">
                <div class="kpi-label">Total Trades</div>
                <div class="kpi-val" id="stat-trades">0</div>
                <div class="kpi-sub">Uzavrete pozicie</div>
            </div>
            <div class="kpi-item">
                <div class="kpi-label">Win / Loss</div>
                <div class="kpi-val" id="stat-winloss">0W / 0L</div>
                <div class="kpi-sub">Zisk vs. strata</div>
            </div>
            <div class="kpi-item">
                <div class="kpi-label">Net PnL</div>
                <div class="kpi-val" id="stat-pnl">+0.00 $</div>
                <div class="kpi-sub" id="stat-pnl-sub">Hruby: +0.00 $ | Poplatky: -0.00 $</div>
            </div>
        </section>

        <section class="section">
            <div class="section-head">
                <div class="section-title"><span class="section-dot"></span>Strategia &amp; Ochrana</div>
                <button class="btn btn-green btn-sm" onclick="saveEngineSettings()">ULOZIT VSETKY NASTAVENIA</button>
            </div>
            <div class="panel">
                <div class="settings-row">
                    <div class="settings-cat">01 / RSI INDIKATOR (TV)</div>
                    <div class="fields">
                        <label class="field">
                            <input type="checkbox" id="s-rsi-enabled" {% if SETTINGS.rsi_enabled %}checked{% endif %}>
                            <b>RSI Aktivny</b>
                        </label>
                        <label class="field">
                            Sviečky:
                            <select id="s-candle-type" class="select-ctl">
                                <option value="normal" {% if SETTINGS.candle_type != 'heikin_ashi' %}selected{% endif %}>Normálne sviečky</option>
                                <option value="heikin_ashi" {% if SETTINGS.candle_type == 'heikin_ashi' %}selected{% endif %}>Heikin-Ashi (HA)</option>
                            </select>
                        </label>
                        <label class="field">
                            Dlzka:
                            <input type="number" id="s-rsi-len" class="input-num" min="2" max="100" value="{{ SETTINGS.rsi_len }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-rsi-buy1-enabled" {% if SETTINGS.rsi_buy1_enabled %}checked{% endif %}>
                            <b>1. BUY:</b>
                            <input type="number" id="s-rsi-buy1" class="input-num" step="0.5" min="5" max="100" value="{{ SETTINGS.rsi_buy1_level }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-rsi-buy2-enabled" {% if SETTINGS.rsi_buy2_enabled %}checked{% endif %}>
                            <b>2. BUY:</b>
                            <input type="number" id="s-rsi-buy2" class="input-num" step="0.5" min="5" max="100" value="{{ SETTINGS.rsi_buy2_level }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-rsi-buy3-enabled" {% if SETTINGS.rsi_buy3_enabled %}checked{% endif %}>
                            <b>3. BUY:</b>
                            <input type="number" id="s-rsi-buy3" class="input-num" step="0.5" min="5" max="100" value="{{ SETTINGS.rsi_buy3_level }}">
                        </label>
                        <label class="field">
                            Horna SELL:
                            <input type="number" id="s-rsi-sell" class="input-num" step="0.5" min="10" max="100" value="{{ SETTINGS.rsi_sell_level }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-rsi-conf" {% if SETTINGS.rsi_only_confirmed %}checked{% endif %}>
                            Po uzavreti sviecky
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-rsi-sell-exit" {% if SETTINGS.rsi_sell_exit_enabled %}checked{% endif %}>
                            <b>Predaj na RSI SELL (zhora nadol)</b>
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-fresh-buy-after-exit" {% if SETTINGS.require_fresh_buy_after_exit %}checked{% endif %}>
                            <b>Po predaji cakat na cisty novy BUY</b>
                        </label>
                        <label class="field">
                            Vyhladenie RSI:
                            <select id="s-rsi-smooth-mode" class="select-ctl">
                                <option value="NONE" {% if SETTINGS.rsi_smooth_mode == 'NONE' %}selected{% endif %}>NONE – bez vyhladenia</option>
                                <option value="SMA" {% if SETTINGS.rsi_smooth_mode == 'SMA' %}selected{% endif %}>SMA</option>
                                <option value="EMA" {% if SETTINGS.rsi_smooth_mode == 'EMA' %}selected{% endif %}>EMA</option>
                                <option value="RMA" {% if SETTINGS.rsi_smooth_mode == 'RMA' %}selected{% endif %}>RMA</option>
                            </select>
                        </label>
                        <label class="field">
                            Dĺžka vyhladenia:
                            <input type="number" id="s-rsi-smooth-len" class="input-num" min="1" max="30" value="{{ SETTINGS.rsi_smooth_len }}">
                        </label>
                        <label class="field"><input type="checkbox" id="s-hma-enabled" {% if SETTINGS.hma_enabled %}checked{% endif %}><b>Zapnúť Trend MA filter (bullish povoľuje BUY)</b></label>
                        <label class="field">Typ čiary:
                            <select id="s-ma-type" class="select-ctl">
                                {% for ma in ['SMA','EMA','HMA','WMA','TMA','RMA','DEMA','TEMA','VWMA'] %}<option value="{{ ma }}" {% if SETTINGS.ma_type == ma %}selected{% endif %}>{{ ma }}</option>{% endfor %}
                            </select>
                        </label>
                        <label class="field">Dĺžka čiary:
                            <input type="number" id="s-ma-period" class="input-num" min="2" max="500" value="{{ SETTINGS.ma_period }}">
                        </label>
                        <label class="field">Zdroj ceny:
                            <select id="s-ma-source" class="select-ctl">
                                {% for src in ['close','open','high','low','hl2','hlc3','ohlc4'] %}<option value="{{ src }}" {% if SETTINGS.ma_source == src %}selected{% endif %}>{{ src|upper }}</option>{% endfor %}
                            </select>
                        </label>
                        <label class="field">Sklon – porovnať sviečok dozadu:
                            <input type="number" id="s-ma-slope-bars" class="input-num" min="1" max="10" value="{{ SETTINGS.ma_slope_bars }}">
                        </label>
                        <label class="field"><input type="checkbox" id="s-ma-require-price" {% if SETTINGS.ma_require_price_pos %}checked{% endif %}><b>Vyžadovať cenu nad/pod MA</b></label>
                        <label class="field"><input type="checkbox" id="s-ma-neutral" {% if SETTINGS.ma_neutral_zone %}checked{% endif %}><b>Neutrálna zóna pri nezhode</b></label>
                        <label class="field"><input type="checkbox" id="s-rsi-15m-filter" {% if SETTINGS.rsi_15m_filter_enabled %}checked{% endif %}><b>Extra RSI 15m filter (iba pri TF pod 15m)</b></label>
                    </div>
                </div>

                <div class="settings-row">
                    <div class="settings-cat">02 / SL, BREAK-EVEN &amp; TTP</div>
                    <div class="fields">
                        <label class="field">
                            <input type="checkbox" id="s-sl-enabled" {% if SETTINGS.sl_enabled %}checked{% endif %}>
                            <b>SL Aktivny</b>
                        </label>
                        <label class="field">
                            Stop-Loss (%):
                            <input type="number" id="s-sl-pct" class="input-num" step="0.1" min="0.05" value="{{ SETTINGS.sl_pct }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-candle-sl-enabled" {% if SETTINGS.candle_sl_enabled %}checked{% endif %}>
                            <b>Knot sviečky SL</b>
                        </label>
                        <label class="field">
                            Sviečky dozadu:
                            <select id="s-candle-sl-lookback" class="select-ctl">
                                <option value="1" {% if SETTINGS.candle_sl_lookback == 1 %}selected{% endif %}>1</option>
                                <option value="2" {% if SETTINGS.candle_sl_lookback == 2 %}selected{% endif %}>2</option>
                                <option value="3" {% if SETTINGS.candle_sl_lookback == 3 %}selected{% endif %}>3</option>
                            </select>
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-ttp-enabled" {% if SETTINGS.ttp_enabled %}checked{% endif %}>
                            <b>TTP &amp; Lock Aktivny</b>
                        </label>
                        <label class="field">
                            Uzamknutie (%):
                            <input type="number" id="s-ttp-lock" class="input-num" step="0.1" min="0.05" value="{{ SETTINGS.ttp_lock_pct }}">
                        </label>
                        <label class="field">
                            TTP odstup (%):
                            <input type="number" id="s-ttp-trail" class="input-num" step="0.05" min="0.05" value="{{ SETTINGS.ttp_trail_pct }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-be-enabled" {% if SETTINGS.be_enabled %}checked{% endif %}>
                            <b>Break-Even Aktívny</b>
                        </label>
                        <label class="field">
                            BE aktivácia (%):
                            <input type="number" id="s-be-activation" class="input-num" step="0.05" min="0.05" value="{{ SETTINGS.be_activation_pct }}">
                        </label>
                        <label class="field">
                            BE rezerva (%):
                            <input type="number" id="s-be-reserve" class="input-num" step="0.01" min="0" value="{{ SETTINGS.be_reserve_pct }}">
                        </label>
                    </div>
                </div>

                <div class="settings-row">
                    <div class="settings-cat">03 / MOTOR &amp; POPLATKY</div>
                    <div class="fields">
                        <label class="field">
                            Pauza po predaji (s):
                            <input type="number" id="s-cooldown" class="input-num" value="{{ SETTINGS.reentry_cooldown_sec }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-sim-fees" {% if SETTINGS.simulate_fees %}checked{% endif %}>
                            Simulovat poplatky
                        </label>
                        <label class="field">
                            Poplatok 1 strana (%):
                            <input type="number" id="s-fee-pct" class="input-num" min="0" max="2" step="0.01" value="{{ SETTINGS.taker_fee_pct }}">
                        </label>
                    </div>
                </div>

                <div class="settings-row">
                    <div class="settings-cat" style="display:flex;flex-direction:column;gap:8px;align-items:flex-start;">
                        <span>04 / POZNÁMKOVÝ BLOK</span>
                        <button type="button" class="btn btn-sm" onclick="saveOperatorNotes()">ULOŽIŤ POZNÁMKY</button>
                    </div>
                    <div class="fields" style="width:100%;">
                        <textarea id="s-operator-notes" class="notes-area" placeholder="Sem si zapis vlastne poznamky alebo nastavenia (ulozia sa natrvalo do stavu bota)...">{{ SETTINGS.operator_notes }}</textarea>
                    </div>
                </div>
            </div>
        </section>

        <section class="section">
            <div class="section-head">
                <div class="section-title"><span class="section-dot"></span>Aktivne pozicie</div>
            </div>
            <div class="panel table-scroll">
                <table>
                    <thead>
                        <tr>
                            <th>Par</th>
                            <th>Cas vstupu</th>
                            <th>Vstup</th>
                            <th>Aktualna</th>
                            <th>Max Cena</th>
                            <th>Aktivny SL / TTP</th>
                            <th>Investicia</th>
                            <th>Cisty PnL</th>
                            <th>Akcia</th>
                        </tr>
                    </thead>
                    <tbody id="active-trades-body">
                        <tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>
                    </tbody>
                </table>
            </div>
        </section>

        <section class="section">
            <div class="section-head">
                <div class="section-title"><span class="section-dot"></span>Skener parov (OKX Live RSI)</div>
            </div>
            <div class="panel table-scroll">
                <table>
                    <thead>
                        <tr>
                            <th>Par</th>
                            <th>Aktualna cena</th>
                            <th>Stav / Indikator</th>
                            <th>Signal</th>
                        </tr>
                    </thead>
                    <tbody id="scanner-body">
                        <tr><td colspan="4" style="text-align:center;color:var(--text-muted);padding:16px;">Nacitavam trhove data...</td></tr>
                    </tbody>
                </table>
            </div>
        </section>

        <section class="section">
            <div class="section-head">
                <div class="section-title"><span class="section-dot"></span>Historia obchodov &amp; Udrzba</div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <button class="btn btn-sm" onclick="clearStuckTrades()">VYCISTIT ZASEKNUTE</button>
                    <button class="btn btn-sm" onclick="clearHistory()">VYCISTIT HISTORIJU</button>
                </div>
            </div>
            <div class="panel table-scroll">
                <table>
                    <thead>
                        <tr>
                            <th>Cas</th>
                            <th>Par</th>
                            <th>Dovod</th>
                            <th>Cisty PnL</th>
                            <th>Poplatky</th>
                        </tr>
                    </thead>
                    <tbody id="history-body">
                        <tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete obchody.</td></tr>
                    </tbody>
                </table>
            </div>
        </section>

        <section class="section">
            <div class="section-head">
                <div class="section-title"><span class="section-dot"></span>Systemove logy (<span id="logs-24h-count">0</span> zaznamov za 24h)</div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <a class="btn btn-orange btn-sm" href="/api/download-logs-24h" download>STIAHNUŤ 24H (.TXT)</a>
                    <button class="btn btn-sm" onclick="clearLogs()">VYCISTIT OKNO</button>
                </div>
            </div>
            <div class="panel logs" id="logs-container">
                <div>Cakam na logy...</div>
            </div>
        </section>
    </div>

    <details class="section" id="tax-archive-section" style="margin-top:18px;margin-bottom:24px;">
        <summary class="section-head" style="cursor:pointer;list-style:none;user-select:none;">
            <div class="section-title"><span class="section-dot"></span>CSV ÚČTOVNÍCTVO · MESAČNÉ DAŇOVÉ ARCHÍVY</div>
            <span class="btn btn-sm">ROZBALIŤ / ZBALIŤ</span>
        </summary>
        <div class="section-head" style="margin-top:10px;">
            <div class="text-muted">Uložené OKX fills, súhrnné výpisy a účtovné pohyby.</div>
            <button class="btn btn-sm" onclick="loadTaxArchives()">OBNOVIŤ ZOZNAM</button>
        </div>
        <div class="panel" id="tax-archive-list" style="padding:12px;">
            Archív načítaj rozbalením tejto sekcie.
        </div>
    </details>

    <div class="toast-container" id="toast-container"></div>

    <script>
        let activeTfUi = "{{ CURRENT_TIMEFRAME|upper }}";
        let activeParallelUi = {{ SETTINGS.max_parallel|int }};
        let activeBudgetUi = {{ SETTINGS.max_budget_cap|int }};
        let activeCandleTypeUi = "{{ SETTINGS.candle_type|default('normal') }}";

        function applySavedTheme() {
            const saved = localStorage.getItem("apex_swiss_theme") || "light";
            const btn = document.getElementById("theme-btn");
            if (saved === "dark") {
                document.documentElement.setAttribute("data-theme", "dark");
                btn.textContent = "REŽIM: TMAVÝ";
            } else {
                document.documentElement.removeAttribute("data-theme");
                btn.textContent = "REŽIM: SVETLÝ";
            }
        }

        function toggleTheme() {
            const isDark = document.documentElement.getAttribute("data-theme") === "dark";
            localStorage.setItem("apex_swiss_theme", isDark ? "light" : "dark");
            applySavedTheme();
        }

        function escapeHtml(val) {
            return String(val ?? "")
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;")
                .replace(/'/g, "&#39;");
        }

        function syncCandleLabels() {
            const isHa = String(activeCandleTypeUi || "normal").toLowerCase() === "heikin_ashi";
            document.getElementById("header-candle-badge").textContent = isHa ? "HEIKIN-ASHI" : "NORMÁLNE";
            document.getElementById("header-candle-type").textContent = isHa ? "HA" : "NORM";
            const sel = document.getElementById("s-candle-type");
            if (sel && document.activeElement !== sel) {
                sel.value = isHa ? "heikin_ashi" : "normal";
            }
        }

        function syncControlHighlights() {
            document.querySelectorAll(".tf-btn").forEach((btn) => {
                const bTf = (btn.getAttribute("data-tf") || "").toUpperCase();
                btn.classList.toggle("btn-orange", bTf === String(activeTfUi || "").toUpperCase());
            });
            document.querySelectorAll(".parallel-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                btn.classList.toggle("btn-orange", bVal === parseInt(activeParallelUi || 0, 10));
            });
            document.querySelectorAll(".budget-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                btn.classList.toggle("btn-orange", bVal === parseInt(activeBudgetUi || 0, 10));
            });
            document.getElementById("header-tf").textContent = String(activeTfUi || "15M").toUpperCase();
            document.getElementById("header-parallel").textContent = String(activeParallelUi || 1) + "x";
            document.getElementById("header-budget").textContent = String(activeBudgetUi || 1000) + " USDC";
            syncCandleLabels();
        }

        function showToast(msg) {
            const c = document.getElementById("toast-container");
            const el = document.createElement("div");
            el.className = "toast";
            el.textContent = msg;
            c.appendChild(el);
            setTimeout(() => el.remove(), 3000);
        }

        async function postApi(url) {
            const r = await fetch(url, { method: "POST" });
            return await r.json();
        }

        async function resetPageFull() {
            showToast("Obnovujem vsetky data zo servera...");
            try {
                await postApi("/api/reset-page");
            } catch (e) {}
            const cleanUrl = window.location.pathname + "?reset=" + Date.now();
            window.location.replace(cleanUrl);
        }

        async function toggleBot() {
            const js = await postApi("/api/toggle-bot");
            if (js.status === "success") {
                const btn = document.getElementById("bot-btn");
                btn.textContent = js.is_bot_active ? "ACTIVE" : "PAUSED";
                btn.className = "btn " + (js.is_bot_active ? "btn-green" : "");
                showToast("Bot: " + (js.is_bot_active ? "ACTIVE" : "PAUSED"));
                refreshStatus();
            }
        }

        async function toggleCompounding() {
            const js = await postApi("/api/toggle-compounding");
            if (js.status === "success") {
                const btn = document.getElementById("compounding-btn");
                btn.textContent = "COMPOUND: " + (js.compounding_enabled ? "ON" : "OFF");
                btn.className = "btn " + (js.compounding_enabled ? "btn-orange" : "");
                showToast("COMPOUND: " + (js.compounding_enabled ? "ON" : "OFF"));
                refreshStatus();
            }
        }

        async function setTf(tf) {
            activeTfUi = String(tf).toUpperCase();
            syncControlHighlights();
            const js = await postApi("/api/set-tf/" + tf);
            if (js.status === "success") {
                activeTfUi = String(js.tf || tf).toUpperCase();
                syncControlHighlights();
                showToast("TF: " + activeTfUi);
                refreshStatus();
            }
        }

        async function setParallel(n) {
            activeParallelUi = parseInt(n, 10);
            syncControlHighlights();
            const js = await postApi("/api/set-parallel/" + n);
            if (js.status === "success") {
                activeParallelUi = parseInt(js.max_parallel || n, 10);
                syncControlHighlights();
                showToast("Paralelne: " + activeParallelUi + "x");
                refreshStatus();
            }
        }

        async function setBudget(a) {
            activeBudgetUi = parseInt(a, 10);
            syncControlHighlights();
            const js = await postApi("/api/set-budget/" + a);
            if (js.status === "success") {
                activeBudgetUi = parseInt(js.max_budget_cap || a, 10);
                syncControlHighlights();
                showToast("Rozpocet: " + activeBudgetUi);
                refreshStatus();
            }
        }

        async function saveEngineSettings() {
            const selectedCandle = document.getElementById("s-candle-type").value;
            const payload = {
                reentry_cooldown_sec: parseInt(document.getElementById("s-cooldown").value, 10),
                simulate_fees: document.getElementById("s-sim-fees").checked,
                taker_fee_pct: parseFloat(document.getElementById("s-fee-pct").value),
                candle_type: selectedCandle,
                rsi_enabled: document.getElementById("s-rsi-enabled").checked,
                rsi_len: parseInt(document.getElementById("s-rsi-len").value, 10),
                rsi_buy1_enabled: document.getElementById("s-rsi-buy1-enabled").checked,
                rsi_buy1_level: parseFloat(document.getElementById("s-rsi-buy1").value),
                rsi_buy2_enabled: document.getElementById("s-rsi-buy2-enabled").checked,
                rsi_buy2_level: parseFloat(document.getElementById("s-rsi-buy2").value),
                rsi_buy3_enabled: document.getElementById("s-rsi-buy3-enabled").checked,
                rsi_buy3_level: parseFloat(document.getElementById("s-rsi-buy3").value),
                rsi_sell_level: parseFloat(document.getElementById("s-rsi-sell").value),
                rsi_only_confirmed: document.getElementById("s-rsi-conf").checked,
                rsi_sell_exit_enabled: document.getElementById("s-rsi-sell-exit").checked,
                require_fresh_buy_after_exit: document.getElementById("s-fresh-buy-after-exit").checked,
                rsi_smooth_mode: document.getElementById("s-rsi-smooth-mode").value,
                rsi_smooth_len: parseInt(document.getElementById("s-rsi-smooth-len").value, 10),
                hma_enabled: document.getElementById("s-hma-enabled").checked,
                ma_type: document.getElementById("s-ma-type").value,
                ma_period: parseInt(document.getElementById("s-ma-period").value, 10),
                ma_source: document.getElementById("s-ma-source").value,
                ma_slope_bars: parseInt(document.getElementById("s-ma-slope-bars").value, 10),
                ma_require_price_pos: document.getElementById("s-ma-require-price").checked,
                ma_neutral_zone: document.getElementById("s-ma-neutral").checked,
                rsi_15m_filter_enabled: document.getElementById("s-rsi-15m-filter").checked,
                operator_notes: document.getElementById("s-operator-notes").value,
                sl_enabled: document.getElementById("s-sl-enabled").checked,
                sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                candle_sl_enabled: document.getElementById("s-candle-sl-enabled").checked,
                candle_sl_lookback: parseInt(document.getElementById("s-candle-sl-lookback").value, 10),
                ttp_enabled: document.getElementById("s-ttp-enabled").checked,
                ttp_lock_pct: parseFloat(document.getElementById("s-ttp-lock").value),
                ttp_trail_pct: parseFloat(document.getElementById("s-ttp-trail").value),
                be_enabled: document.getElementById("s-be-enabled").checked,
                be_activation_pct: parseFloat(document.getElementById("s-be-activation").value),
                be_reserve_pct: parseFloat(document.getElementById("s-be-reserve").value),
            };
            const r = await fetch("/api/update-engine-settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const js = await r.json();
            if (js.status === "success") {
                activeCandleTypeUi = (js.settings && js.settings.candle_type) || selectedCandle;
                syncControlHighlights();
                showToast("Nastavenia RSI a Trend MA uložené.");
                refreshStatus();
            } else {
                showToast(js.message || "Chyba pri ukladani");
            }
        }

        async function saveOperatorNotes() {
            const notesVal = document.getElementById("s-operator-notes").value;
            const r = await fetch("/api/save-notes", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ operator_notes: notesVal })
            });
            const js = await r.json();
            if (js.status === "success") {
                showToast("Poznamky ulozene.");
            } else {
                showToast(js.message || "Chyba pri ukladani poznamok");
            }
        }

        async function sellNow() { const js = await postApi("/api/sell-now"); if (js.status === "success") { showToast("Predane: " + (js.sold || []).join(", ")); refreshStatus(); } }
        async function sellSingleCoin(c) { const js = await postApi("/api/sell-coin/" + c); if (js.status === "success") { showToast("Predane: " + js.sold); refreshStatus(); } }
        async function clearStuckTrades() { const js = await postApi("/api/clear-stuck-trades"); if (js.status === "success") { showToast("Vycistene: " + (js.cleared || 0)); refreshStatus(); } }
        async function clearHistory() { const js = await postApi("/api/clear-history"); if (js.status === "success") { showToast("Historia vycistena."); refreshStatus(); } }
        async function clearLogs() { await postApi("/api/clear-logs"); refreshStatus(); }

        async function manualBuyCustom() {
            const inp = document.getElementById("custom-coin");
            const coin = (inp.value || "").trim().toUpperCase();
            if (!coin) return;
            const js = await postApi("/api/manual-buy/" + coin);
            if (js.status === "success") { inp.value = ""; showToast("Nakup odoslany: " + js.symbol); refreshStatus(); }
            else showToast(js.message || "Chyba");
        }

        async function refreshStatus() {
            try {
                const r = await fetch("/api/status?t=" + Date.now(), { cache: "no-store" });
                if (!r.ok) return;
                const d = await r.json();
                if (d.tf) activeTfUi = String(d.tf).toUpperCase();
                const srvSettings = d.settings || {};
                if (srvSettings.max_parallel) activeParallelUi = parseInt(srvSettings.max_parallel, 10);
                if (srvSettings.max_budget_cap) activeBudgetUi = parseInt(srvSettings.max_budget_cap, 10);
                if (srvSettings.candle_type) activeCandleTypeUi = String(srvSettings.candle_type);
                const notesEl = document.getElementById("s-operator-notes");
                if (notesEl && document.activeElement !== notesEl && typeof srvSettings.operator_notes === "string") {
                    notesEl.value = srvSettings.operator_notes;
                }
                syncControlHighlights();

                document.getElementById("header-account-mode").textContent = d.account_mode || "DEMO";
                document.getElementById("header-balance").textContent = Number(d.balance || 0).toFixed(2) + " " + (d.balance_ccy || "USDC");
                document.getElementById("current-stage").textContent = d.current_stage || "";
                document.getElementById("last-update-tag").textContent = "Aktualizacia: " + (d.server_time || "--:--:--");
                document.getElementById("logs-24h-count").textContent = String(d.logs_24h_count || 0);

                const st = d.stats || {};
                document.getElementById("stat-winrate").textContent = Number(st.win_rate || 0).toFixed(1) + "%";
                document.getElementById("stat-trades").textContent = String(st.total_trades || 0);
                document.getElementById("stat-winloss").textContent = (st.wins || 0) + "W / " + (st.losses || 0) + "L";
                const netPnl = Number(st.total_pnl || 0);
                const pnlEl = document.getElementById("stat-pnl");
                pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                pnlEl.className = "kpi-val " + (netPnl >= 0 ? "text-green" : "text-red");
                document.getElementById("stat-pnl-sub").textContent = "Hruby: " + Number(st.gross_pnl || 0).toFixed(2) + " $ | Poplatky: -" + Number(st.total_fees || 0).toFixed(2) + " $";

                const act = d.active_trades || {};
                const keys = Object.keys(act);
                document.getElementById("sell-btn").disabled = keys.length === 0;
                const actBody = document.getElementById("active-trades-body");
                if (!keys.length) {
                    actBody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>';
                } else {
                    actBody.innerHTML = keys.map((c) => {
                        const t = act[c];
                        const p = Number(t.live_pnl_pct || 0);
                        const u = Number(t.live_pnl_quote ?? t.live_pnl_usdc ?? 0);
                        const q = String(t.quote_ccy || (String(t.market_pair || '').split('-').pop()) || 'USDC');
                        const cls = u >= 0 ? "text-green" : "text-red";
                        const stopVal = Number(t.active_stop_price || 0);
                        const stopTxt = stopVal > 0
                            ? (t.ttp_active ? '<span class="tag tag-green">TTP · ' + stopVal.toFixed(4) + '</span>' : (t.be_active ? '<span class="tag tag-orange">BE · ' + stopVal.toFixed(4) + '</span>' : '<span class="tag tag-red">SL · ' + stopVal.toFixed(4) + '</span>'))
                            : '<span class="tag tag-muted">OFF</span>';
                        return '<tr><td><b>' + escapeHtml(t.market_pair) + '</b></td><td>' + escapeHtml(t.bought_at || "--") + '</td><td>' + Number(t.entry_price).toFixed(4) + '</td><td>' + Number(t.current_price).toFixed(4) + '</td><td>' + Number(t.highest_price || t.current_price).toFixed(4) + '</td><td>' + stopTxt + '</td><td>' + Number(t.invested_quote ?? t.invested_usdc ?? 0).toFixed(2) + ' ' + escapeHtml(q) + '</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + p.toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' ' + escapeHtml(q) + ')</td><td><button class="btn btn-sm btn-red" onclick="sellSingleCoin(\'' + escapeHtml(c) + '\')">SELL</button></td></tr>';
                    }).join("");
                }

                const sc = d.scanner || {};
                const scKeys = Object.keys(sc);
                const scBody = document.getElementById("scanner-body");
                if (scKeys.length) {
                    scBody.innerHTML = scKeys.map((c) => {
                        const x = sc[c];
                        const col = x.status_color || "muted";
                        const badgeCls = "tag tag-" + col;
                        return '<tr><td><b>' + escapeHtml(x.symbol) + '</b></td><td>' + Number(x.price || 0).toFixed(5) + '</td><td class="text-muted">' + escapeHtml(x.signal_note || "--") + '</td><td><span class="' + badgeCls + '">' + escapeHtml(x.exec_signal || x.signal) + '</span></td></tr>';
                    }).join("");
                }

                const hist = d.history || [];
                const hBody = document.getElementById("history-body");
                if (hist.length) {
                    hBody.innerHTML = hist.slice(0, 30).map((h) => {
                        const u = Number(h.pnl_quote ?? h.pnl_usdc ?? 0);
                        const q = String(h.quote_ccy || 'USDC');
                        const fee = Number(h.fee_quote ?? h.fee_usdc ?? 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        return '<tr><td>' + escapeHtml(h.time) + '</td><td><b>' + escapeHtml(h.symbol) + '</b></td><td>' + escapeHtml(h.reason) + '</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + Number(h.pnl_pct || 0).toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' ' + escapeHtml(q) + ')</td><td>-' + fee.toFixed(2) + ' ' + escapeHtml(q) + '</td></tr>';
                    }).join("");
                } else {
                    hBody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete obchody.</td></tr>';
                }

                const logs = d.logs || [];
                const lBox = document.getElementById("logs-container");
                if (logs.length) lBox.innerHTML = logs.slice(0, 80).map((l) => '<div>' + escapeHtml(l) + '</div>').join("");
            } catch (err) {
                console.error("refreshStatus error:", err);
            }
        }

        function openTaxArchivePicker() {
            const section = document.getElementById("tax-archive-section");
            if (section) {
                section.open = true;
                section.scrollIntoView({ behavior: "smooth", block: "start" });
            }
            loadTaxArchives();
        }

        async function loadTaxArchives() {
            const box = document.getElementById("tax-archive-list");
            if (!box) return;
            try {
                const response = await fetch("/api/tax-archives", { cache: "no-store" });
                const data = await response.json();
                if (!response.ok || data.status !== "success") throw new Error(data.message || "Archív sa nepodarilo načítať.");
                if (!data.archives || !data.archives.length) {
                    box.innerHTML = '<span class="text-muted">Zatiaľ nie sú uložené žiadne mesačné výpisy. Prvý sa vytvorí po potvrdenom BUY alebo SELL vykonaní na OKX.</span>';
                    return;
                }
                box.innerHTML = data.archives.map((a) => {
                    const isRawBills = a.kind === 'raw_bills';
                    const isMovements = a.kind === 'movements';
                    // Quarterly bill archive names are stored as YYYY_Qn, while
                    // the dedicated endpoint deliberately accepts YYYY-Qn.
                    const archiveUrl = isRawBills
                        ? '/api/tax-bill-archives/' + encodeURIComponent(String(a.month).replace('_', '-'))
                        : '/api/tax-archives/' + encodeURIComponent(a.month) + (isMovements ? '?kind=movements' : '');
                    const archiveLabel = isRawBills
                        ? 'Pôvodný štvrťročný OKX bill archív'
                        : (isMovements ? 'Vklady, výbery a interné prevody' : 'Spot BUY/SELL fills');
                    return '<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0;border-bottom:1px solid var(--border);">' +
                        '<div><b>' + escapeHtml(a.month) + '</b><div class="text-muted" style="font-size:12px;">' + archiveLabel + ' · ' + (Number(a.size_bytes || 0) / 1024).toFixed(1) + ' KB · CSV</div></div>' +
                        '<a class="btn btn-orange btn-sm" href="' + archiveUrl + '" download>STIAHNUŤ CSV</a>' +
                        '</div>';
                }).join("");
            } catch (err) {
                box.textContent = "Chyba načítania mesačných archívov: " + err.message;
            }
        }

        applySavedTheme();
        syncControlHighlights();
        refreshStatus();
        setInterval(refreshStatus, 4000);
    </script>
</body>
</html>
"""


# autoescape=True: obsah ako operator_notes sa nikdy nevloží do HTML ako kód (ochrana pred XSS).
_DASHBOARD_TEMPLATE = Environment(autoescape=True).from_string(HTML_TEMPLATE_CONTENT)


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    rendered = _DASHBOARD_TEMPLATE.render(
        IS_BOT_ACTIVE=IS_BOT_ACTIVE,
        CURRENT_TIMEFRAME=CURRENT_TIMEFRAME,
        CURRENT_STAGE=CURRENT_STAGE,
        SETTINGS=SETTINGS,
        OKX_ACCOUNT_MODE=OKX_ACCOUNT_MODE,
    )
    return HTMLResponse(
        content=rendered,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/status")
async def get_status():
    _prune_old_logs()
    # The dashboard polls every 4 seconds, while the OKX balance cache is
    # valid for 15 seconds. Read a fresh cache entry directly so each browser
    # poll does not occupy a worker thread just to return the same balance.
    requested_balance_ccy = str(ACTIVE_BALANCE_CCY or "USDC").upper()
    cached_balance = _BALANCE_CACHE.get(requested_balance_ccy)
    if cached_balance is not None and (time.time() - cached_balance[0]) < BALANCE_CACHE_TTL_SEC:
        balance = cached_balance[1]
        balance_ccy = cached_balance[2]
    else:
        balance = await fetch_account_capital(requested_balance_ccy)
        balance_ccy = requested_balance_ccy
    return JSONResponse({
        "is_bot_active": IS_BOT_ACTIVE,
        "account_mode": OKX_ACCOUNT_MODE,
        "tf": CURRENT_TIMEFRAME,
        "current_stage": CURRENT_STAGE,
        "balance": round(balance, 2),
        "balance_ccy": balance_ccy,
        "server_time": get_sk_time_str(),
        "stats": calculate_stats(),
        "settings": SETTINGS,
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:80],
        "logs_24h_count": len(SYSTEM_LOG_24H_ENTRIES),
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
