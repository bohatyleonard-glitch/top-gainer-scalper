import asyncio
import base64
import csv
import io
import sqlite3
import shutil
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from jinja2 import Template
import uvicorn

# --- OKX KLUCE & BEZPECNOST (NACITAVAJU SA Z ENV PREMENNYCH) ---
OKX_API_KEY = os.getenv("OKX_API_KEY", "").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "").strip()

# --- TELEGRAM NOTIFIKACIE & INTERAKTIVNY BOT ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

# Sukromne poziadavky (zostatok, nakup, predaj) -> OKX Demo EEA (x-simulated-trading: 1)
_env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
OKX_DEMO_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or "www.okx.com" in _env_demo_url) else _env_demo_url
# Verejne trhove data (live sviecky ako v TradingView, tickery, instrumenty) -> OKX Live
OKX_PUBLIC_URL = os.getenv("OKX_PUBLIC_URL", "https://www.okx.com").strip().rstrip("/")
# Bezpecnostna poistka pre tuto DEMO testovaciu verziu: privatne OKX poziadavky
# vzdy posielaju simulated-trading header. Live rezim sa touto verziou neda zapnut env premennou.
OKX_SIMULATED = "1"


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

# Samostatna evidencia skutocnych OKX vykonani (nezavisi od obchodnej strategie).
def _resolve_trade_db_path() -> str:
    custom = os.getenv("APEX_TRADE_DB", "").strip()
    if custom:
        return custom
    try:
        os.makedirs("/var/data", exist_ok=True)
        probe = "/var/data/.apex_trade_db_write_test"
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return "/var/data/apex_trade_history.sqlite3"
    except Exception:
        return "apex_trade_history.sqlite3"

TRADE_DB_PATH = _resolve_trade_db_path()
BACKUP_DIR = os.getenv("APEX_BACKUP_DIR", os.path.join(os.path.dirname(TRADE_DB_PATH) or ".", "apex_backups"))
TAX_ACCESS_TOKEN = os.getenv("APEX_TAX_ACCESS_TOKEN", "").strip()
LOG_RETENTION_SEC = 2 * 3600
LOG_24H_RETENTION_SEC = 24 * 3600
BALANCE_CACHE_TTL_SEC = 15.0
_BALANCE_429_BACKOFF_UNTIL = 0.0

ALLOWED_TIMEFRAMES = ["3m", "5m", "8m", "10m", "15m", "20m", "30m", "45m", "1h", "2h", "4h"]
SUB_15M_TIMEFRAMES = {"3m", "5m", "8m", "10m"}
ALLOWED_BUDGET_CAPS = [500, 1000, 2000, 3000, 5000, 10000]

# Vylucujeme iba BTC, ETH a stabilne meny ako BASE assety v USDC paroch.
# Zoznam sa pouziva spolu s kontrolou instType=SPOT a state=live z OKX.
STABLECOIN_BASES = {
    "USDT", "USDC", "DAI", "FDUSD", "USDE", "USDS", "TUSD", "USDP",
    "PYUSD", "USDD", "FRAX", "LUSD", "GUSD", "EURC", "EURS", "USTC",
    "UST", "USDJ", "USDK", "USDX", "USDSB", "USD1", "RLUSD", "BUSD",
}
EXCLUDED_SYMBOLS = {"BTC-USDC", "ETH-USDC"}
DEMO_REJECTED_COOLDOWN: dict[str, float] = {}
DEMO_REJECTED_COOLDOWN_SEC = 1800.0

# --- GLOBALNY STAV BOTA ---
IS_BOT_ACTIVE = True
CURRENT_TIMEFRAME = "15M"
CURRENT_STAGE = "STAV: RSI Long Engine pripraveny (Live OKX sviecky + Demo exekucia)..."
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
LAST_TRADE_TIME: dict[str, float] = {}
LAST_EXECUTED_SIGNAL_CANDLE_TS: dict[str, str] = {}
LAST_EXECUTED_SELL_CANDLE_TS: dict[str, str] = {}
AWAITING_FRESH_BUY_AFTER_EXIT: dict[str, bool] = {}
RSI_WAS_BELOW_BUY_LEVEL: dict[str, bool] = {}
HMA_WAS_RED_AFTER_EXIT: dict[str, bool] = {}
HMA_CYCLE_RESET_SEEN: dict[str, bool] = {}  # per-symbol reset after switching to HMA
CLOSED_TRADES_HISTORY: list[dict] = []
MARKET_SCANNER_CACHE: dict[str, dict] = {}
SYSTEM_LOG_ENTRIES: list[dict] = []
SYSTEM_LOG_24H_ENTRIES: list[dict] = []
SYSTEM_LOGS: list[str] = []
trade_lock = asyncio.Lock()

SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "reentry_cooldown_sec": 900,
    "require_fresh_buy_after_exit": True,
    "simulate_fees": True,
    "taker_fee_pct": 0.10,
    "candle_type": "normal",
    "strategy_mode": "RSI",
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
    "rsi_smooth_len": 3,
    "trend_ma_enabled": False,
    "hma_rsi_filter_enabled": True,
    "hma_rsi_red_exit_enabled": True,
    "trend_ma_type": "HMA",
    "trend_ma_len": 65,
    "trend_ma_src": "close",
    "trend_ma_slope_bars": 1,
    "trend_ma_require_price_pos": True,
    "trend_ma_use_neutral": False,
    "operator_notes": "",
    "sl_enabled": True,
    "sl_pct": 1.2,
    "candle_sl_enabled": False,
    "candle_sl_lookback": 2,
    "ttp_enabled": True,
    "ttp_lock_pct": 1.0,
    "ttp_trail_pct": 0.35,
    "be_enabled": False,
    "be_activation_pct": 0.50,
}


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


def save_persistent_data():
    try:
        _ensure_parent_dir(STATE_FILE)
        _prune_old_logs()
        payload = {
            "settings": SETTINGS,
            "active_trades": ACTIVE_TRADES,
            "last_signal_ts": LAST_EXECUTED_SIGNAL_CANDLE_TS,
            "last_sell_signal_ts": LAST_EXECUTED_SELL_CANDLE_TS,
            "awaiting_fresh_buy_after_exit": AWAITING_FRESH_BUY_AFTER_EXIT,
            "rsi_was_below_buy_level": RSI_WAS_BELOW_BUY_LEVEL,
            "hma_was_red_after_exit": HMA_WAS_RED_AFTER_EXIT,
            "hma_cycle_reset_seen": HMA_CYCLE_RESET_SEEN,
            "history": CLOSED_TRADES_HISTORY[:100],
            "logs": SYSTEM_LOGS[:100],
            "log_entries": SYSTEM_LOG_ENTRIES[:100],
            "log_entries_24h": SYSTEM_LOG_24H_ENTRIES[:800],
        }
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception:
        pass


def load_persistent_data():
    global SETTINGS, ACTIVE_TRADES, LAST_EXECUTED_SIGNAL_CANDLE_TS, LAST_EXECUTED_SELL_CANDLE_TS, AWAITING_FRESH_BUY_AFTER_EXIT, RSI_WAS_BELOW_BUY_LEVEL, HMA_WAS_RED_AFTER_EXIT, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
    try:
        if not os.path.exists(STATE_FILE):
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
            saved_budget = int(safe_float(SETTINGS.get("max_budget_cap"), 1000.0))
            SETTINGS["max_budget_cap"] = float(saved_budget if saved_budget in ALLOWED_BUDGET_CAPS else 1000)
            if str(SETTINGS.get("rsi_smooth_type", "EMA")).upper() not in {"EMA", "RMA", "SMA"}:
                SETTINGS["rsi_smooth_type"] = "EMA"
            SETTINGS["rsi_smooth_len"] = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
            legacy_rsi = bool(SETTINGS.get("rsi_enabled", True))
            legacy_hma = bool(SETTINGS.get("trend_ma_enabled", False))
            if "strategy_mode" in saved_settings:
                mode = str(saved_settings.get("strategy_mode") or "RSI").upper()
            else:
                mode = "RSI" if legacy_rsi or not legacy_hma else "HMA"
            if mode not in {"RSI", "HMA"}:
                mode = "RSI"
            SETTINGS["strategy_mode"] = mode
            SETTINGS["rsi_enabled"] = (mode == "RSI")
            SETTINGS["trend_ma_enabled"] = (mode == "HMA")
            SETTINGS["hma_rsi_filter_enabled"] = bool(SETTINGS.get("hma_rsi_filter_enabled", True))
            SETTINGS["hma_rsi_red_exit_enabled"] = bool(SETTINGS.get("hma_rsi_red_exit_enabled", True))
            if str(SETTINGS.get("trend_ma_type", "HMA")).upper() not in {"SMA", "EMA", "HMA", "WMA", "TMA", "RMA", "DEMA", "TEMA", "VWMA"}:
                SETTINGS["trend_ma_type"] = "HMA"
            SETTINGS["trend_ma_len"] = max(2, min(500, int(safe_float(SETTINGS.get("trend_ma_len"), 65))))
            if str(SETTINGS.get("trend_ma_src", "close")).lower() not in {"close", "open", "high", "low", "hl2", "hlc3", "ohlc4"}:
                SETTINGS["trend_ma_src"] = "close"
            SETTINGS["trend_ma_slope_bars"] = max(1, min(10, int(safe_float(SETTINGS.get("trend_ma_slope_bars"), 1))))
            SETTINGS["trend_ma_require_price_pos"] = bool(SETTINGS.get("trend_ma_require_price_pos", True))
            SETTINGS["trend_ma_use_neutral"] = bool(SETTINGS.get("trend_ma_use_neutral", False))
            SETTINGS["operator_notes"] = str(SETTINGS.get("operator_notes") or "")
            SETTINGS["rsi_buy1_enabled"] = bool(SETTINGS.get("rsi_buy1_enabled", True))
            SETTINGS["rsi_buy2_enabled"] = bool(SETTINGS.get("rsi_buy2_enabled", True))
            SETTINGS["rsi_buy3_enabled"] = bool(SETTINGS.get("rsi_buy3_enabled", True))
            SETTINGS["rsi_buy1_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy1_level"), 30.0)))
            SETTINGS["rsi_buy2_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy2_level"), 40.0)))
            SETTINGS["rsi_buy3_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy3_level"), 50.0)))
            SETTINGS["candle_sl_enabled"] = bool(SETTINGS.get("candle_sl_enabled", False))
            SETTINGS["candle_sl_lookback"] = max(1, min(3, int(safe_float(SETTINGS.get("candle_sl_lookback"), 2))))
            SETTINGS["be_enabled"] = bool(SETTINGS.get("be_enabled", False))
            SETTINGS["be_activation_pct"] = max(0.05, min(10.0, safe_float(SETTINGS.get("be_activation_pct"), 0.50)))
        saved_active = payload.get("active_trades")
        if isinstance(saved_active, dict):
            ACTIVE_TRADES.clear()
            ACTIVE_TRADES.update(saved_active)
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
        saved_hma_red = payload.get("hma_was_red_after_exit")
        if isinstance(saved_hma_red, dict):
            HMA_WAS_RED_AFTER_EXIT.clear()
            HMA_WAS_RED_AFTER_EXIT.update({str(k): bool(v) for k, v in saved_hma_red.items()})
        saved_hma_cycle_reset = payload.get("hma_cycle_reset_seen")
        if isinstance(saved_hma_cycle_reset, dict):
            HMA_CYCLE_RESET_SEEN.clear()
            HMA_CYCLE_RESET_SEEN.update({str(k): bool(v) for k, v in saved_hma_cycle_reset.items()})
        saved_history = payload.get("history")
        if isinstance(saved_history, list):
            CLOSED_TRADES_HISTORY[:] = saved_history[:200]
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
    except Exception:
        pass


def log_event(msg: str, persist: bool = False):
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
        save_persistent_data()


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
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:
        pass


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

    primary_base = OKX_DEMO_BASE_URL or "https://eea.okx.com"
    fallback_bases = [b for b in ["https://www.okx.com", "https://eea.okx.com"] if b.rstrip("/") != primary_base.rstrip("/")]

    first_res = _okx_single_base_request_sync(primary_base, method, request_path, body)
    if first_res.get("code") == "0":
        return first_res

    # POST objednavky nikdy automaticky neopakujeme na inom hoste: pri timeout/503
    # mohla prva burza objednavku prijat a retry by vytvoril duplicitny obchod.
    is_transient_503 = method.upper() == "GET" and (str(first_res.get("code")) in {"503", "-1"} or "503" in str(first_res.get("msg", "")))
    if is_transient_503:
        for fb in fallback_bases:
            fb_res = _okx_single_base_request_sync(fb, method, request_path, body)
            if fb_res.get("code") == "0":
                now_ts = time.time()
                if now_ts - _LAST_503_FALLBACK_LOG_TS >= 300:
                    _LAST_503_FALLBACK_LOG_TS = now_ts
                    log_event(f"OKX {primary_base} vratil 503 - automaticky prepnute na zalozny {fb}.")
                return fb_res

    return first_res


async def okx_request(method: str, request_path: str, body: str = "") -> dict:
    return await asyncio.to_thread(okx_request_sync, method, request_path, body)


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
                    # Na obchodovanie pouzivame iba skutocne dostupny zostatok,
                    # nie equity/cash balance, ktore mozu zahrnat zamknute prostriedky.
                    avail = safe_float(item.get("availBal"), 0.0)
                    if avail > balances_by_ccy.get(item_ccy, 0.0):
                        balances_by_ccy[item_ccy] = avail

            if balances_by_ccy.get(preferred, 0.0) > 0:
                ACTIVE_BALANCE_CCY = preferred
                val = balances_by_ccy[preferred]
                _BALANCE_CACHE[preferred] = (now_ts, val, ACTIVE_BALANCE_CCY)
                return val

            # APEX obchoduje USDC pary: USDT sa nesmie ticho pouzit ako nahrada rozpoctu.
            ACTIVE_BALANCE_CCY = preferred
            _BALANCE_CACHE[preferred] = (now_ts, 0.0, ACTIVE_BALANCE_CCY)
            return 0.0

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
            return max(1e-8, lot_sz), max(1e-8, min_sz)
    except Exception:
        pass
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


def calc_simulated_fee_metrics(invested_usdc: float, exit_value_usdc: float) -> tuple[float, float, float]:
    if not SETTINGS.get("simulate_fees", True):
        return 0.0, 0.0, 0.0
    fee_rate = max(0.0, safe_float(SETTINGS.get("taker_fee_pct"), 0.10)) / 100.0
    entry_fee = invested_usdc * fee_rate
    exit_fee = exit_value_usdc * fee_rate
    return round(entry_fee, 4), round(exit_fee, 4), round(entry_fee + exit_fee, 4)


def record_closed_trade(
    symbol: str,
    pnl_pct: float,
    pnl_usdc: float,
    reason: str,
    gross_pnl_pct: float | None = None,
    gross_pnl_usdc: float | None = None,
    fee_usdc: float = 0.0,
    persist: bool = False,
    entry_ts: int = 0,
    exit_ts: int = 0,
    entry_price: float = 0.0,
    exit_price: float = 0.0,
    amount: float = 0.0,
):
    g_pct = pnl_pct if gross_pnl_pct is None else gross_pnl_pct
    g_usdc = pnl_usdc if gross_pnl_usdc is None else gross_pnl_usdc
    result_badge = "🟩" if pnl_usdc >= 0 else "🟥"
    trade_rec = {
        "time": get_sk_time_str(),
        "symbol": symbol,
        "result_badge": result_badge,
        "pnl_pct": round(pnl_pct, 2),
        "pnl_usdc": round(pnl_usdc, 2),
        "gross_pnl_pct": round(g_pct, 2),
        "gross_pnl_usdc": round(g_usdc, 2),
        "fee_usdc": round(fee_usdc, 4),
        "reason": reason,
        "entry_ts": int(entry_ts or 0),
        "exit_ts": int(exit_ts or 0),
        "entry_price": round(safe_float(entry_price), 12),
        "exit_price": round(safe_float(exit_price), 12),
        "amount": round(safe_float(amount), 12),
    }
    CLOSED_TRADES_HISTORY.insert(0, trade_rec)
    if len(CLOSED_TRADES_HISTORY) > 200:
        del CLOSED_TRADES_HISTORY[200:]
    if persist:
        save_persistent_data()


def calculate_stats() -> dict:
    total = len(CLOSED_TRADES_HISTORY)
    wins = sum(1 for t in CLOSED_TRADES_HISTORY if safe_float(t.get("pnl_usdc")) > 0)
    losses = total - wins
    total_pnl = sum(safe_float(t.get("pnl_usdc")) for t in CLOSED_TRADES_HISTORY)
    gross_pnl = sum(safe_float(t.get("gross_pnl_usdc"), safe_float(t.get("pnl_usdc"))) for t in CLOSED_TRADES_HISTORY)
    total_fees = sum(safe_float(t.get("fee_usdc"), 0.0) for t in CLOSED_TRADES_HISTORY)
    win_rate = (wins / total * 100.0) if total > 0 else 0.0
    return {
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "total_pnl": round(total_pnl, 2),
        "gross_pnl": round(gross_pnl, 2),
        "total_fees": round(total_fees, 2),
        "win_rate": round(win_rate, 1),
    }


def update_top_liquid_symbols_sync():
    """Dynamicky vyber najlikvidnejsich USDC spot parov, ktore OKX oznacuje ako live."""
    global TOP_LIQUID_SYMBOLS
    try:
        inst_res = okx_public_request_sync("/api/v5/public/instruments?instType=SPOT")
        tick_res = okx_public_request_sync("/api/v5/market/tickers?instType=SPOT")
        if inst_res.get("code") != "0" or tick_res.get("code") != "0":
            log_event(f"Top tokeny: OKX metadata/tickers chyba (instruments={inst_res.get('code')}, tickers={tick_res.get('code')}); ponechavam posledny platny zoznam.")
            return
        live_usdc = set()
        for item in inst_res.get("data", []):
            inst = str(item.get("instId") or "").upper()
            base = str(item.get("baseCcy") or "").upper()
            quote = str(item.get("quoteCcy") or "").upper()
            state = str(item.get("state") or "").lower()
            if quote == "USDC" and base and base not in STABLECOIN_BASES and base not in {"BTC", "ETH"} and state == "live":
                live_usdc.add(inst)
        candidates = []
        for ticker in tick_res.get("data", []):
            inst = str(ticker.get("instId") or "").upper()
            if inst not in live_usdc:
                continue
            quote_volume = safe_float(ticker.get("volCcy24h"), 0.0)
            last_price = safe_float(ticker.get("last"), 0.0)
            if quote_volume > 0 and last_price > 0:
                candidates.append((quote_volume, inst))
        candidates.sort(key=lambda x: x[0], reverse=True)
        selected = [inst for _, inst in candidates[:20]]
        # Ak je realne dostupnych menej ako 20, zobrazime presny pocet. Ziadny fiktivny fallback.
        if selected:
            old = list(TOP_LIQUID_SYMBOLS)
            TOP_LIQUID_SYMBOLS = selected
            if old != selected:
                log_event(f"Top 20 USDC spot universe aktualizovany: {len(selected)} parov (BTC/ETH/stablecoiny vylucene).", persist=True)
        else:
            log_event("Top tokeny: OKX nevratil ziadny vhodny USDC spot par; ponechavam posledny platny zoznam.")
    except Exception as e:
        log_event(f"Chyba pri aktualizacii top symbolov: {e}")


async def update_top_liquid_symbols():
    await asyncio.to_thread(update_top_liquid_symbols_sync)


# ==============================================================================
# HEIKIN-ASHI KONVERZIA & VYPOCET RSI + TREND MA PRO INDIKATOR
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
        vol = safe_float(c[5], 0.0) if len(c) > 5 else 0.0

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
            "volume": vol,
        })
        prev_ha_open = ha_open
        prev_ha_close = ha_close

    return ha_list


def compute_heikin_ashi_closes(candles: list) -> list[float]:
    return [item["close"] for item in compute_heikin_ashi_candles_data(candles)]


def _extract_ohlcv_series(candles: list, use_ha: bool = False) -> tuple[list[float], list[float], list[float], list[float], list[float]]:
    if use_ha:
        rows = compute_heikin_ashi_candles_data(candles)
        opens = [r["open"] for r in rows]
        highs = [r["high"] for r in rows]
        lows = [r["low"] for r in rows]
        closes = [r["close"] for r in rows]
        vols = [safe_float(r.get("volume"), 0.0) for r in rows]
        return opens, highs, lows, closes, vols

    opens = [safe_float(c[1], 0.0) for c in candles]
    highs = [safe_float(c[2], 0.0) for c in candles]
    lows = [safe_float(c[3], 0.0) for c in candles]
    closes = [safe_float(c[4], 0.0) for c in candles]
    vols = [safe_float(c[5], 0.0) if len(c) > 5 else 0.0 for c in candles]
    return opens, highs, lows, closes, vols


def _select_price_source(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    src_mode: str = "close",
) -> list[float]:
    mode = str(src_mode or "close").lower().strip()
    if mode == "open":
        return list(opens)
    if mode == "high":
        return list(highs)
    if mode == "low":
        return list(lows)
    if mode == "hl2":
        return [(h + l) / 2.0 for h, l in zip(highs, lows)]
    if mode == "hlc3":
        return [(h + l + c) / 3.0 for h, l, c in zip(highs, lows, closes)]
    if mode == "ohlc4":
        return [(o + h + l + c) / 4.0 for o, h, l, c in zip(opens, highs, lows, closes)]
    return list(closes)


def _ma_sma(series: list[float | None], length: int) -> list[float | None]:
    n = len(series)
    length = max(1, int(length))
    out: list[float | None] = [None] * n
    if n < length:
        return out
    for i in range(length - 1, n):
        window = series[i - length + 1 : i + 1]
        if any(v is None for v in window):
            continue
        out[i] = sum(float(v) for v in window) / length
    return out


def _ma_ema(series: list[float | None], length: int) -> list[float | None]:
    n = len(series)
    length = max(1, int(length))
    out: list[float | None] = [None] * n
    valid = [(i, float(v)) for i, v in enumerate(series) if v is not None]
    if len(valid) < length:
        return out
    alpha = 2.0 / (length + 1.0)
    init_idx, _ = valid[length - 1]
    acc = sum(val for _, val in valid[:length]) / length
    out[init_idx] = acc
    for idx, val in valid[length:]:
        acc = alpha * val + (1.0 - alpha) * acc
        out[idx] = acc
    return out


def _ma_rma(series: list[float | None], length: int) -> list[float | None]:
    n = len(series)
    length = max(1, int(length))
    out: list[float | None] = [None] * n
    valid = [(i, float(v)) for i, v in enumerate(series) if v is not None]
    if len(valid) < length:
        return out
    alpha = 1.0 / length
    init_idx, _ = valid[length - 1]
    acc = sum(val for _, val in valid[:length]) / length
    out[init_idx] = acc
    for idx, val in valid[length:]:
        acc = alpha * val + (1.0 - alpha) * acc
        out[idx] = acc
    return out


def _ma_wma(series: list[float | None], length: int) -> list[float | None]:
    n = len(series)
    length = max(1, int(length))
    out: list[float | None] = [None] * n
    if n < length:
        return out
    denom = length * (length + 1) / 2.0
    for i in range(length - 1, n):
        window = series[i - length + 1 : i + 1]
        if any(v is None for v in window):
            continue
        weighted_sum = sum((idx + 1) * float(val) for idx, val in enumerate(window))
        out[i] = weighted_sum / denom
    return out


def _ma_hma(series: list[float | None], length: int) -> list[float | None]:
    length = max(2, int(length))
    half_len = max(1, math.floor(length / 2))
    sqrt_len = max(1, round(math.sqrt(length)))
    wma_half = _ma_wma(series, half_len)
    wma_full = _ma_wma(series, length)
    diff_series: list[float | None] = [
        (2.0 * h - f) if (h is not None and f is not None) else None
        for h, f in zip(wma_half, wma_full)
    ]
    return _ma_wma(diff_series, sqrt_len)


def _ma_tma(series: list[float | None], length: int) -> list[float | None]:
    length = max(1, int(length))
    len1 = max(1, math.ceil(length / 2))
    len2 = max(1, math.floor(length / 2) + 1)
    return _ma_sma(_ma_sma(series, len1), len2)


def _ma_dema(series: list[float | None], length: int) -> list[float | None]:
    e1 = _ma_ema(series, length)
    e2 = _ma_ema(e1, length)
    return [
        (2.0 * a - b) if (a is not None and b is not None) else None
        for a, b in zip(e1, e2)
    ]


def _ma_tema(series: list[float | None], length: int) -> list[float | None]:
    e1 = _ma_ema(series, length)
    e2 = _ma_ema(e1, length)
    e3 = _ma_ema(e2, length)
    return [
        (3.0 * (a - b) + c) if (a is not None and b is not None and c is not None) else None
        for a, b, c in zip(e1, e2, e3)
    ]


def _ma_vwma(series: list[float | None], volumes: list[float], length: int) -> list[float | None]:
    n = len(series)
    length = max(1, int(length))
    out: list[float | None] = [None] * n
    if n < length or len(volumes) < n:
        return out
    for i in range(length - 1, n):
        window_s = series[i - length + 1 : i + 1]
        window_v = volumes[i - length + 1 : i + 1]
        if any(v is None for v in window_s):
            continue
        vol_sum = sum(max(0.0, float(v)) for v in window_v)
        if vol_sum <= 0:
            out[i] = sum(float(v) for v in window_s) / length
        else:
            pv_sum = sum(float(s_val) * max(0.0, float(v_val)) for s_val, v_val in zip(window_s, window_v))
            out[i] = pv_sum / vol_sum
    return out


def compute_trend_ma_pro_series(
    candles: list,
    ma_type: str = "HMA",
    ma_len: int = 65,
    ma_src: str = "close",
    slope_bars: int = 1,
    require_price_pos: bool = True,
    use_neutral_zone: bool = False,
    use_ha: bool = False,
) -> dict:
    """Presny prepis Pine Script indikatora 'Trend MA Pro (Bullish / Bearish)'."""
    opens, highs, lows, closes, vols = _extract_ohlcv_series(candles, use_ha=use_ha)
    n = len(closes)
    if n == 0:
        return {
            "ready": False,
            "ma_val": None,
            "trend_state": 0,
            "prev_trend_state": 0,
            "bull_flip": False,
            "bear_flip": False,
            "color_label": "NEUTRAL",
        }

    src_vals: list[float | None] = list(_select_price_source(opens, highs, lows, closes, src_mode=ma_src))
    m_type = str(ma_type or "HMA").upper().strip()
    m_len = max(2, min(500, int(ma_len)))
    s_bars = max(1, min(10, int(slope_bars)))

    if m_type == "SMA":
        ma_series = _ma_sma(src_vals, m_len)
    elif m_type == "EMA":
        ma_series = _ma_ema(src_vals, m_len)
    elif m_type == "HMA":
        ma_series = _ma_hma(src_vals, m_len)
    elif m_type == "WMA":
        ma_series = _ma_wma(src_vals, m_len)
    elif m_type == "TMA":
        ma_series = _ma_tma(src_vals, m_len)
    elif m_type == "RMA":
        ma_series = _ma_rma(src_vals, m_len)
    elif m_type == "DEMA":
        ma_series = _ma_dema(src_vals, m_len)
    elif m_type == "TEMA":
        ma_series = _ma_tema(src_vals, m_len)
    elif m_type == "VWMA":
        ma_series = _ma_vwma(src_vals, vols, m_len)
    else:
        ma_series = _ma_ema(src_vals, m_len)

    trend_states: list[int] = [0] * n
    curr_state = 0
    for i in range(n):
        ma_now = ma_series[i]
        ma_prev = ma_series[i - s_bars] if i >= s_bars else None
        if ma_now is not None and ma_prev is not None:
            is_rising = ma_now > ma_prev
            is_falling = ma_now < ma_prev
            c_price = closes[i]
            is_bull = is_rising and (not require_price_pos or c_price >= ma_now)
            is_bear = is_falling and (not require_price_pos or c_price <= ma_now)
            if is_bull:
                curr_state = 1
            elif is_bear:
                curr_state = -1
            elif use_neutral_zone:
                curr_state = 0
        trend_states[i] = curr_state

    # HMA/MA sa vzdy vyhodnocuje na poslednej realnej sviecke; bez offsetu.
    eval_idx = n - 1
    prev_idx = eval_idx - 1

    last_ma = ma_series[eval_idx] if n > 0 else None
    last_state = trend_states[eval_idx] if n > 0 else 0
    prev_state = trend_states[prev_idx] if prev_idx >= 0 else 0
    bull_flip = (last_state == 1) and (prev_state != 1)
    bear_flip = (last_state == -1) and (prev_state != -1)

    if last_state == 1:
        color_lbl = "ZELENA"
    elif last_state == -1:
        color_lbl = "CERVENA"
    else:
        color_lbl = "NEUTRAL"

    return {
        "ready": last_ma is not None and last_state != 0,
        "ma_val": last_ma,
        "trend_state": last_state,
        "prev_trend_state": prev_state,
        "bull_flip": bull_flip,
        "bear_flip": bear_flip,
        "color_label": color_lbl,
    }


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

    alpha = (1.0 / length) if mode == "RMA" else (2.0 / (length + 1.0))
    valid_slice = [(i, float(rsi_vals[i])) for i in range(first_idx, n) if rsi_vals[i] is not None]
    if len(valid_slice) < length:
        return out

    init_idx, _ = valid_slice[length - 1]
    acc = sum(val for _, val in valid_slice[:length]) / length
    out[init_idx] = acc

    for idx, val in valid_slice[length:]:
        acc = alpha * val + (1.0 - alpha) * acc
        out[idx] = acc

    return out


def _get_effective_rsi_series(closes: list[float], length: int) -> list[float | None]:
    raw_series = compute_tradingview_rsi_series(closes, length)
    if bool(SETTINGS.get("rsi_smooth_enabled", False)):
        s_type = str(SETTINGS.get("rsi_smooth_type", "EMA")).upper().strip()
        s_len = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
        return smooth_rsi_series(raw_series, smooth_type=s_type, smooth_len=s_len)
    return raw_series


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


def _check_15m_hma_green_filter(
    symbol: str,
    ma_len: int,
    ma_src: str,
    slope_bars: int,
    require_price_pos: bool,
    use_ha: bool,
    only_confirmed: bool,
) -> tuple[bool, str]:
    """Nákupná poistka pre 3m/5m: 15m HMA musí byť aktuálne zelená."""
    min_needed = max(35, int(ma_len) + int(slope_bars) + 15)
    res = okx_public_request_sync(
        f"/api/v5/market/candles?instId={symbol}&bar=15m&limit=300"
    )
    if res.get("code") != "0" or not res.get("data"):
        return False, "Chýbajú 15M sviečky pre HMA poistku"

    candles_15m = list(reversed(res["data"]))
    if only_confirmed:
        eval_candles = [c for c in candles_15m[:-1] if len(c) <= 8 or str(c[8]) == "1"]
        if len(eval_candles) < min_needed:
            eval_candles = candles_15m[:-1]
    else:
        eval_candles = candles_15m

    if len(eval_candles) < min_needed:
        return False, "Nedostatok uzavretých 15M sviečok pre HMA poistku"

    info = compute_trend_ma_pro_series(
        eval_candles,
        ma_type="HMA",
        ma_len=ma_len,
        ma_src=ma_src,
        slope_bars=slope_bars,
        require_price_pos=require_price_pos,
        use_neutral_zone=True,
        use_ha=use_ha,
    )
    color = str(info.get("color_label", "NEUTRAL"))
    value = info.get("ma_val")
    value_text = f" ({value:.6f})" if isinstance(value, (int, float)) else ""
    if int(info.get("trend_state", 0)) != 1:
        return False, f"15M HMA je {color}{value_text} – nákup zablokovaný"
    return True, f"15M HMA ZELENÁ{value_text}"


# ============================================================================== 
# TRADE HISTORY / TAX RECORDS - IBA EVIDENCIA REALNYCH OKX FILLov
# ============================================================================== 
@contextmanager
def _tax_db():
    parent = os.path.dirname(TRADE_DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(TRADE_DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_trade_history_db():
    with _tax_db() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS orders (
            ord_id TEXT PRIMARY KEY, inst_id TEXT NOT NULL, side TEXT NOT NULL,
            cl_ord_id TEXT, source TEXT, requested_sz TEXT, state TEXT,
            created_at TEXT NOT NULL, raw_json TEXT NOT NULL DEFAULT '{}'
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS fills (
            trade_id TEXT PRIMARY KEY, ord_id TEXT NOT NULL, inst_id TEXT NOT NULL,
            side TEXT NOT NULL, fill_sz TEXT NOT NULL, fill_px TEXT NOT NULL,
            fee TEXT NOT NULL, fee_ccy TEXT NOT NULL, fill_time TEXT NOT NULL,
            gross_quote TEXT NOT NULL, net_base TEXT NOT NULL, net_quote TEXT NOT NULL, raw_json TEXT NOT NULL,
            FOREIGN KEY(ord_id) REFERENCES orders(ord_id)
        )""")
        fill_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(fills)").fetchall()}
        if "net_quote" not in fill_columns:
            db.execute("ALTER TABLE fills ADD COLUMN net_quote TEXT NOT NULL DEFAULT '0'")
        db.execute("CREATE INDEX IF NOT EXISTS idx_fills_month ON fills(fill_time)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(ord_id)")
        db.commit()


def tax_record_order(order_response: dict, symbol: str, side: str, requested_sz: str, source: str = "AUTO") -> str:
    data = order_response.get("data") or []
    if not data:
        return ""
    item = data[0]
    ord_id = str(item.get("ordId") or "").strip()
    if not ord_id:
        return ""
    with _tax_db() as db:
        db.execute("""INSERT INTO orders(ord_id,inst_id,side,cl_ord_id,source,requested_sz,state,created_at,raw_json)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(ord_id) DO UPDATE SET
            state=excluded.state, raw_json=excluded.raw_json""",
            (ord_id, symbol, side.lower(), str(item.get("clOrdId") or ""), source,
             str(requested_sz), "accepted",
             datetime.now(timezone.utc).isoformat(), json.dumps(order_response, ensure_ascii=False)))
        db.commit()
    return ord_id


def _decimal_text(value) -> str:
    try:
        return format(float(value or 0), ".16g")
    except Exception:
        return "0"


async def sync_order_fills(ord_id: str, symbol: str):
    """Nacita fills priradene k objednavke; trade_id je primarny kluc proti duplicitam."""
    if not ord_id or not symbol:
        return 0
    detail_path = "/api/v5/trade/order?" + urllib.parse.urlencode({"instId": symbol, "ordId": ord_id})
    detail_res = await okx_request("GET", detail_path)
    if detail_res.get("code") == "0" and detail_res.get("data"):
        state = str(detail_res["data"][0].get("state") or "unknown")
        with _tax_db() as db:
            db.execute("UPDATE orders SET state=?, raw_json=? WHERE ord_id=?",
                       (state, json.dumps(detail_res["data"][0], ensure_ascii=False), ord_id))
    # OKX vracia najviac 100 fillov na stranu; stránkujeme cez tradeId,
    # aby veľké objednávky neprišli o staršie vykonania.
    all_fills = []
    after_trade_id = ""
    seen_trade_ids = set()
    for _page in range(100):
        params = {"instId": symbol, "ordId": ord_id, "limit": "100"}
        if after_trade_id:
            params["after"] = after_trade_id
        path = "/api/v5/trade/fills?" + urllib.parse.urlencode(params)
        res = await okx_request("GET", path)
        if res.get("code") != "0":
            log_event(f"Tax Records: nepodarilo sa nacitat fills pre {symbol}/{ord_id}: {res.get('msg','OKX chyba')}")
            return 0
        page = res.get("data") or []
        if not page:
            break
        fresh = []
        for item in page:
            tid = str(item.get("tradeId") or "").strip()
            if tid and tid not in seen_trade_ids:
                seen_trade_ids.add(tid)
                fresh.append(item)
        all_fills.extend(fresh)
        if len(page) < 100 or not fresh:
            break
        next_cursor = str(page[-1].get("tradeId") or "").strip()
        if not next_cursor or next_cursor == after_trade_id:
            break
        after_trade_id = next_cursor
    inserted = 0
    with _tax_db() as db:
        for f in all_fills:
            trade_id = str(f.get("tradeId") or "").strip()
            if not trade_id:
                continue
            sz = safe_float(f.get("fillSz"), 0.0)
            px = safe_float(f.get("fillPx"), 0.0)
            fee = safe_float(f.get("fee"), 0.0)
            fee_ccy = str(f.get("feeCcy") or "").upper()
            side = str(f.get("side") or "").lower()
            base_ccy = symbol.split("-")[0].upper()
            gross_quote = sz * px
            # Hrube fill mnozstvo ostava zachovane. Net base sa upravi len ak OKX strhol fee v base mene.
            net_base = (sz - abs(fee)) if side == "buy" and fee_ccy == base_ccy else ((sz + abs(fee)) if side == "sell" and fee_ccy == base_ccy else sz)
            quote_ccy = symbol.split("-")[-1].upper()
            net_quote = (gross_quote + abs(fee)) if side == "buy" and fee_ccy == quote_ccy else ((gross_quote - abs(fee)) if side == "sell" and fee_ccy == quote_ccy else gross_quote)
            raw_fill_time = str(f.get("fillTime") or "")
            try:
                fill_time_iso = datetime.fromtimestamp(int(raw_fill_time) / 1000.0, timezone.utc).isoformat()
            except Exception:
                fill_time_iso = raw_fill_time
            cur = db.execute("""INSERT OR IGNORE INTO fills
                (trade_id,ord_id,inst_id,side,fill_sz,fill_px,fee,fee_ccy,fill_time,gross_quote,net_base,net_quote,raw_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (trade_id, str(f.get("ordId") or ord_id), str(f.get("instId") or symbol), side,
                 _decimal_text(sz), _decimal_text(px), _decimal_text(fee), fee_ccy,
                 fill_time_iso, _decimal_text(gross_quote), _decimal_text(net_base), _decimal_text(net_quote),
                 json.dumps(f, ensure_ascii=False)))
            inserted += max(0, cur.rowcount)
            if cur.rowcount > 0 and side == "buy" and sz > 0:
                LAST_TRADE_TIME[symbol.split("-")[0]] = time.time()
        db.commit()
    return inserted


async def sync_recent_trade_fills():
    try:
        with _tax_db() as db:
            rows = db.execute("""SELECT ord_id, inst_id FROM orders
                WHERE lower(COALESCE(state,'')) NOT IN ('filled','canceled')
                UNION
                SELECT ord_id, inst_id FROM (SELECT ord_id, inst_id FROM orders ORDER BY created_at DESC LIMIT 500)""").fetchall()
        for row in rows:
            await sync_order_fills(str(row["ord_id"]), str(row["inst_id"]))
            await asyncio.sleep(0.15)
    except Exception as e:
        log_event(f"Tax Records sync chyba: {e}")


def create_trade_backup() -> dict:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    now = get_sk_now()
    daily = os.path.join(BACKUP_DIR, f"trade_history_daily_{now:%Y-%m-%d}.sqlite3")
    monthly = os.path.join(BACKUP_DIR, f"trade_history_monthly_{now:%Y-%m}.sqlite3")
    yearly = os.path.join(BACKUP_DIR, f"trade_history_yearly_{now:%Y}.sqlite3")
    # Dennu zalohu obnovujeme pri kazdom manualnom/dennom behu; mesacna a rocna sa nikdy neprepisuje.
    src = sqlite3.connect(TRADE_DB_PATH, timeout=20)
    try:
        for target, overwrite in ((daily, True), (monthly, False), (yearly, False)):
            if overwrite or not os.path.exists(target):
                dst = sqlite3.connect(target)
                try:
                    src.backup(dst)
                    integrity = dst.execute("PRAGMA integrity_check").fetchone()
                    if not integrity or str(integrity[0]).lower() != "ok":
                        raise RuntimeError(f"SQLite backup integrity check failed: {integrity}")
                    dst.commit()
                finally:
                    dst.close()
    finally:
        src.close()
    # Rotacia len denných kopii; mesacne a rocne archivy sa neprepisuju.
    daily_files = sorted([os.path.join(BACKUP_DIR, x) for x in os.listdir(BACKUP_DIR) if x.startswith("trade_history_daily_")])
    for old in daily_files[:-30]:
        try: os.remove(old)
        except OSError: pass
    return {"last_backup": datetime.fromtimestamp(os.path.getmtime(daily), timezone.utc).isoformat(),
            "size_bytes": os.path.getsize(daily), "daily_file": daily}


async def tax_sync_loop():
    while True:
        try:
            await sync_recent_trade_fills()
        except Exception as e:
            log_event(f"Tax Records periodic sync chyba: {e}")
        await asyncio.sleep(300)


async def tax_backup_loop():
    while True:
        try:
            create_trade_backup()
        except Exception as e:
            log_event(f"Tax Records: zaloha zlyhala: {e}")
        await asyncio.sleep(24 * 3600)


def _tax_auth_ok(request: Request) -> bool:
    # Citlive daňové exporty a databáza sú dostupné len po nastavení samostatného tokenu v Render env.
    return bool(TAX_ACCESS_TOKEN) and request.headers.get("X-APEX-TAX-TOKEN", "") == TAX_ACCESS_TOKEN


def tax_summary() -> dict:
    with _tax_db() as db:
        fills = db.execute("SELECT COUNT(*) AS n, MAX(fill_time) AS last_fill FROM fills").fetchone()
        orders = db.execute("SELECT COUNT(*) AS n FROM orders").fetchone()
        months = db.execute("SELECT COUNT(DISTINCT substr(fill_time,1,6)) AS n FROM fills WHERE length(fill_time)>=6").fetchone()
    backup_path = os.path.join(BACKUP_DIR, f"trade_history_daily_{get_sk_now():%Y-%m-%d}.sqlite3")
    return {"orders": int(orders["n"] or 0), "fills": int(fills["n"] or 0),
            "months": int(months["n"] or 0), "last_fill": fills["last_fill"],
            "backup_exists": os.path.exists(backup_path),
            "backup_size": os.path.getsize(backup_path) if os.path.exists(backup_path) else 0,
            "backup_mtime": datetime.fromtimestamp(os.path.getmtime(backup_path), timezone.utc).isoformat() if os.path.exists(backup_path) else None,
            "token_configured": bool(TAX_ACCESS_TOKEN)}


# ==============================================================================
# STRATEGIA (PINE SCRIPT RSI LONG ONLY + TREND MA PRO FILTER / STANDALONE + HA / NORMAL + 1% LOCK & TTP + SL + RSI SELL EXIT)
# ==============================================================================

def evaluate_strategy_sync(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    global MARKET_SCANNER_CACHE
    coin_key = symbol.split("-")[0]
    tf_norm = str(bar_tf or "15m").lower().strip()

    strategy_mode = str(SETTINGS.get("strategy_mode", "RSI")).upper().strip()
    if strategy_mode not in {"RSI", "HMA"}:
        strategy_mode = "RSI"
    rsi_enabled = strategy_mode == "RSI"
    trend_ma_enabled = strategy_mode == "HMA"
    rsi_len = max(2, min(100, int(SETTINGS.get("rsi_len", 14))))
    active_buy_zones = get_active_buy_zones()
    sell_level = safe_float(SETTINGS.get("rsi_sell_level"), 60.0)
    only_conf = bool(SETTINGS.get("rsi_only_confirmed", True))
    rsi_sell_exit_enabled = bool(SETTINGS.get("rsi_sell_exit_enabled", True))
    use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
    candle_mode_tag = "HA" if use_ha else "NORM"

    hma_rsi_filter_enabled = bool(SETTINGS.get("hma_rsi_filter_enabled", True))
    hma_rsi_red_exit_enabled = bool(SETTINGS.get("hma_rsi_red_exit_enabled", True))
    trend_ma_needed = trend_ma_enabled or rsi_enabled
    # Obe nové HMA funkcie používajú výhradne HMA, nie iný typ MA.
    trend_ma_type = "HMA"
    trend_ma_len = max(2, min(500, int(safe_float(SETTINGS.get("trend_ma_len"), 65))))
    trend_ma_src = str(SETTINGS.get("trend_ma_src", "close")).lower().strip()
    trend_ma_slope_bars = max(1, min(10, int(safe_float(SETTINGS.get("trend_ma_slope_bars"), 1))))
    trend_ma_req_pos = bool(SETTINGS.get("trend_ma_require_price_pos", True))
    trend_ma_use_neutral = bool(SETTINGS.get("trend_ma_use_neutral", False))

    try:
        min_needed = max(35, rsi_len + 20, (trend_ma_len + trend_ma_slope_bars + 15) if trend_ma_needed else 35)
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

        # Čistá HMA stratégia vždy pracuje iba s uzavretými sviečkami.
        # RSI rešpektuje používateľské nastavenie potvrdenia sviečky.
        if strategy_mode == "HMA" or only_conf:
            eval_candles = [c for c in candles[:-1] if len(c) <= 8 or str(c[8]) == "1"]
            if len(eval_candles) < max(rsi_len + 3, 10):
                eval_candles = candles[:-1]
        else:
            eval_candles = candles

        closes = compute_heikin_ashi_closes(eval_candles) if use_ha else [safe_float(c[4], 0.0) for c in eval_candles]
        rsi_series = _get_effective_rsi_series(closes, rsi_len)

        rsi_curr = rsi_series[-1] if len(rsi_series) >= 1 else None
        rsi_prev = rsi_series[-2] if len(rsi_series) >= 2 else None
        signal_candle_ts = str(eval_candles[-1][0]) if eval_candles else ""

        trend_info = None
        hma_filter_info = None
        hma_exit_info = None
        hma_exit_candle_ts = ""
        trend_tag = ""

        # Samostatna Trend MA strategia pouziva typ z nastaveni.
        if trend_ma_enabled:
            trend_info = compute_trend_ma_pro_series(
                eval_candles,
                ma_type=trend_ma_type,
                ma_len=trend_ma_len,
                ma_src=trend_ma_src,
                slope_bars=trend_ma_slope_bars,
                require_price_pos=trend_ma_req_pos,
                use_neutral_zone=trend_ma_use_neutral,
                use_ha=use_ha,
            )

        # RSI HMA poistka je vzdy samostatna skutocna HMA.
        # Nepouziva vysledok samostatnej Trend MA strategie, aby jej nastavenie
        # ani typ ciary nemenili spravanie RSI poistky.
        # Neutralny stav je pre poistku skutocne NEUTRAL (nie drzany predchadzajuci trend),
        # a preto pri zapnutej poistke nepovoli novy RSI LONG nakup.
        if rsi_enabled:
            # HMA poistky (nákupný filter aj RED EXIT) sa vždy vyhodnocujú
            # z poslednej uzavretej sviečky, aj keď RSI povoľuje intrabar signály.
            closed_hma_candles = [c for c in candles[:-1] if len(c) <= 8 or str(c[8]) == "1"]
            if len(closed_hma_candles) < max(trend_ma_len + trend_ma_slope_bars + 2, 10):
                closed_hma_candles = candles[:-1]
            if closed_hma_candles:
                hma_exit_candle_ts = str(closed_hma_candles[-1][0])
                hma_filter_info = compute_trend_ma_pro_series(
                    closed_hma_candles,
                    ma_type="HMA",
                    ma_len=trend_ma_len,
                    ma_src=trend_ma_src,
                    slope_bars=trend_ma_slope_bars,
                    require_price_pos=trend_ma_req_pos,
                    use_neutral_zone=True,
                    use_ha=use_ha,
                )
                hma_exit_info = hma_filter_info

        display_trend_info = trend_info or hma_filter_info
        if display_trend_info is not None:
            display_type = trend_ma_type if trend_info is not None else "HMA"
            t_col = display_trend_info.get("color_label", "NEUTRAL")
            t_val = display_trend_info.get("ma_val")
            t_val_s = f" ({t_val:.4f})" if isinstance(t_val, (int, float)) else ""
            trend_tag = f" | {display_type}({trend_ma_len}): {t_col}{t_val_s}"

        buy_signal = False
        matched_buy_zone = ""
        matched_buy_level = 0.0
        sell_signal = False
        sell_reason = ""
        block_reason = ""

        require_fresh_after_exit = bool(SETTINGS.get("require_fresh_buy_after_exit", True))
        cooldown_sec = max(0.0, safe_float(SETTINGS.get("reentry_cooldown_sec"), 900.0))
        sec_since_last_trade = time.time() - safe_float(LAST_TRADE_TIME.get(coin_key), 0.0) if coin_key in LAST_TRADE_TIME else 999999.0

        # Po predaji musí HMA najskôr aspoň raz prejsť do červenej. Až potom
        # sa povoľuje nový RSI BUY crossover pri opätovne zelenej HMA.
        if AWAITING_FRESH_BUY_AFTER_EXIT.get(coin_key, False):
            if hma_filter_info is not None and int(hma_filter_info.get("trend_state", 0)) == -1:
                if not HMA_WAS_RED_AFTER_EXIT.get(coin_key, False):
                    HMA_WAS_RED_AFTER_EXIT[coin_key] = True
                    save_persistent_data()

        filter_15m_info = ""
        zones_summary = "/".join(f"{lvl:.0f}" for _, lvl in active_buy_zones) if active_buy_zones else "OFF"
        conf_tag = "ZAVRETA" if (only_conf or strategy_mode == "HMA") else "LIVE"
        smooth_tag = ""
        if bool(SETTINGS.get("rsi_smooth_enabled", False)):
            st_lbl = str(SETTINGS.get("rsi_smooth_type", "EMA")).upper()
            sl_lbl = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
            smooth_tag = f" [{st_lbl}({sl_lbl})]"

        # ======================================================================
        # REZIM 1: RSI VYPNUTE + ZAPNUTY IBA TREND MA INDIKATOR (STANDALONE)
        # ======================================================================
        if strategy_mode == "HMA" and trend_info is not None:
            t_state = int(trend_info.get("trend_state", 0))
            ma_value = safe_float(trend_info.get("ma_val"), 0.0)
            # Uzavretá sviečka sa posudzuje podľa rovnakého zdroja sviečok (HA/NORM),
            # ktorý je zvolený v APEXe. Nad čiarou + zelený trend = BUY.
            hma_close = safe_float(eval_candles[-1][4], 0.0) if eval_candles else 0.0
            if use_ha and eval_candles:
                hma_close = compute_heikin_ashi_closes(eval_candles)[-1]
            close_above_hma = ma_value > 0 and hma_close > ma_value
            close_below_hma = ma_value > 0 and hma_close < ma_value

            # Po prepnutí RSI -> HMA sa každý token musí najskôr dostať do resetu:
            # uzavretá sviečka POD HMA alebo potvrdený ČERVENÝ stav HMA.
            # Až na neskoršej sviečke, ktorá sa uzavrie NAD HMA pri ZELENEJ HMA,
            # vznikne nový BUY. Tým sa zakáže nákup uprostred už rozbehnutého trendu.
            cycle_reset_seen = bool(HMA_CYCLE_RESET_SEEN.get(coin_key, False))
            reset_condition = (t_state == -1) or close_below_hma
            if reset_condition and not cycle_reset_seen:
                HMA_CYCLE_RESET_SEEN[coin_key] = True
                cycle_reset_seen = True
                save_persistent_data()
                log_event(
                    f"HMA CYKLUS RESET [{coin_key}]: potvrdený pokles pod HMA({trend_ma_len}) "
                    f"alebo červená HMA; čakám na nový uzavretý návrat nad zelenú HMA.",
                    persist=True,
                )

            if close_above_hma and t_state == 1:
                if coin_key in ACTIVE_TRADES:
                    block_reason = "Token už je nakúpený"
                elif not cycle_reset_seen:
                    block_reason = (
                        f"Po prepnutí na HMA čakám na dokončenie cyklu: najprv uzavretie pod "
                        f"HMA({trend_ma_len}) alebo červenú HMA, potom nový návrat nad zelenú HMA"
                    )
                elif LAST_EXECUTED_SIGNAL_CANDLE_TS.get(coin_key) == signal_candle_ts:
                    block_reason = "Čakám na nový uzavretý HMA BUY signál po predaji"
                elif AWAITING_FRESH_BUY_AFTER_EXIT.get(coin_key, False) and not RSI_WAS_BELOW_BUY_LEVEL.get(coin_key, False):
                    block_reason = f"Po predaji čakám na pokles pod HMA({trend_ma_len}) alebo červený trend a nový zelený signál"
                elif sec_since_last_trade < cooldown_sec:
                    rem = max(0, int(cooldown_sec - sec_since_last_trade))
                    block_reason = f"Pauza po obchode ({rem}s)"
                else:
                    AWAITING_FRESH_BUY_AFTER_EXIT[coin_key] = False
                    RSI_WAS_BELOW_BUY_LEVEL[coin_key] = False
                    buy_signal = True
                    matched_buy_zone = f"HMA({trend_ma_len}) NOVÝ CYKLUS: NAD ČIAROU + ZELENÁ"

            # Predaj pri ktorejkoľvek z podmienok: uzavretie pod čiarou ALEBO červená HMA.
            if (close_below_hma or t_state == -1) and LAST_EXECUTED_SELL_CANDLE_TS.get(coin_key) != signal_candle_ts:
                sell_signal = True
                sell_reason = f"HMA EXIT [{candle_mode_tag}] (uzavretie pod HMA({trend_ma_len}) alebo červená HMA)"

            signal_note = f"[{candle_mode_tag}] {trend_ma_type}({trend_ma_len}): {trend_info.get('color_label', 'NEUTRAL')} [{conf_tag}]"
            if isinstance(trend_info.get("ma_val"), (int, float)):
                signal_note = f"[{candle_mode_tag}] {trend_ma_type}({trend_ma_len}): {trend_info['ma_val']:.4f} ({trend_info.get('color_label', 'NEUTRAL')}) [{conf_tag}]"

        # ======================================================================
        # REZIM 2 & 3: ZAPNUTE RSI (SAMOSTATNE ALEBO S TREND MA ZELENYM FILTROM)
        # ======================================================================
        elif rsi_curr is None or rsi_prev is None:
            signal_note = f"Nedostatok dat pre RSI [{candle_mode_tag}]{trend_tag}"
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
                block_reason = "RSI a Trend MA su vypnute"
            elif not active_buy_zones:
                block_reason = "Vsetky 3 BUY hladiny su vypnute"
            elif crossover_buy:
                if hma_rsi_filter_enabled and (hma_filter_info is None or int(hma_filter_info.get("trend_state", 0)) != 1):
                    t_col = hma_filter_info.get("color_label", "NEUTRAL") if hma_filter_info else "NEDOSTUPNA"
                    block_reason = f"HMA poistka: HMA({trend_ma_len}) je {t_col} (RSI LONG nákup iba na zelenej)"
                elif coin_key in ACTIVE_TRADES:
                    block_reason = "Token uz je nakupeny"
                elif LAST_EXECUTED_SIGNAL_CANDLE_TS.get(coin_key) == signal_candle_ts:
                    block_reason = "Cakam na novy RSI BUY signal po predaji"
                elif require_fresh_after_exit and AWAITING_FRESH_BUY_AFTER_EXIT.get(coin_key, False) and hma_rsi_filter_enabled:
                    if not HMA_WAS_RED_AFTER_EXIT.get(coin_key, False):
                        block_reason = "Po predaji čakám na ČERVENÚ HMA a následnú zmenu na ZELENÚ"
                    elif hma_filter_info is None or int(hma_filter_info.get("trend_state", 0)) != 1:
                        hma_color = hma_filter_info.get("color_label", "NEDOSTUPNÁ") if hma_filter_info else "NEDOSTUPNÁ"
                        block_reason = f"Po predaji čakám na ZELENÚ HMA (aktuálne {hma_color})"
                    elif sec_since_last_trade >= cooldown_sec:
                        AWAITING_FRESH_BUY_AFTER_EXIT[coin_key] = False
                        HMA_WAS_RED_AFTER_EXIT[coin_key] = False
                        RSI_WAS_BELOW_BUY_LEVEL[coin_key] = False
                        buy_signal = True
                    else:
                        rem = max(0, int(cooldown_sec - sec_since_last_trade))
                        block_reason = f"Pauza po predaji ({rem}s) pred novým BUY"
                else:
                    if sec_since_last_trade < cooldown_sec:
                        rem = max(0, int(cooldown_sec - sec_since_last_trade))
                        block_reason = f"Pauza po obchode ({rem}s)"
                    else:
                        AWAITING_FRESH_BUY_AFTER_EXIT[coin_key] = False
                        HMA_WAS_RED_AFTER_EXIT[coin_key] = False
                        RSI_WAS_BELOW_BUY_LEVEL[coin_key] = False
                        buy_signal = True

                if buy_signal and tf_norm in {"3m", "5m"}:
                    ok_15m_hma, msg_15m_hma = _check_15m_hma_green_filter(
                        symbol,
                        ma_len=trend_ma_len,
                        ma_src=trend_ma_src,
                        slope_bars=trend_ma_slope_bars,
                require_price_pos=trend_ma_req_pos,
                        use_ha=use_ha,
                        only_confirmed=only_conf,
                    )
                    filter_15m_info = f" | {msg_15m_hma}"
                    if not ok_15m_hma:
                        buy_signal = False
                        block_reason = msg_15m_hma

                # Zachovávame pôvodnú 15M RSI poistku pre všetky pod-15M TF.
                if buy_signal and tf_norm in SUB_15M_TIMEFRAMES:
                    ok_15m, msg_15m = _check_15m_rsi_live_filter(symbol, rsi_len, matched_buy_level, use_ha)
                    filter_15m_info += f" | {msg_15m}"
                    if not ok_15m:
                        buy_signal = False
                        block_reason = msg_15m

            if rsi_enabled and rsi_sell_exit_enabled and crossunder_sell:
                if LAST_EXECUTED_SELL_CANDLE_TS.get(coin_key) != signal_candle_ts:
                    sell_signal = True
                    sell_reason = f"RSI SELL [{candle_mode_tag}] (pretnutie {sell_level:.1f} zhora nadol)"

            # NOVÉ: v RSI režime uzavri otvorenú LONG pozíciu pri potvrdenom
            # preklopení rovnakej HMA poistky zo zelenej/neutralnej do červenej.
            # HMA sa počíta z rovnakých uzavretých sviečok, TF, HA/NORM,
            # dĺžky, zdroja a sklonu ako nákupná HMA poistka. RSI SELL toggle
            # toto pravidlo nevypína. Kontrola je iba pre už otvorenú pozíciu.
            hma_bear_flip = bool(hma_exit_info and hma_exit_info.get("bear_flip", False))
            if (
                rsi_enabled
                and hma_rsi_red_exit_enabled
                and coin_key in ACTIVE_TRADES
                and hma_exit_info is not None
                and int(hma_exit_info.get("trend_state", 0)) == -1
                and hma_exit_candle_ts
                and LAST_EXECUTED_SELL_CANDLE_TS.get(coin_key) != hma_exit_candle_ts
            ):
                sell_signal = True
                signal_candle_ts = hma_exit_candle_ts
                sell_reason = f"HMA RED EXIT [{candle_mode_tag}] (HMA({trend_ma_len}) sa po uzavretí sviečky zmenila na ČERVENÚ)"

            signal_note = f"[{candle_mode_tag}] RSI({rsi_len}){smooth_tag}: {rsi_curr:.2f} (pred {rsi_prev:.2f}) | Buy>{zones_summary} / Sell<{sell_level:.0f} [{conf_tag}]{filter_15m_info}{trend_tag}"

        is_in_trade = coin_key in ACTIVE_TRADES

        if is_in_trade:
            t_obj = ACTIVE_TRADES.get(coin_key, {})
            ttp_on = bool(t_obj.get("ttp_active", False))
            stop_p = safe_float(t_obj.get("active_stop_price"), 0.0)
            if sell_signal:
                exec_sig = sell_reason.split("[")[0].strip() + f" [{candle_mode_tag}]"
                status_color = "red"
                sig_code = "SELL"
            elif ttp_on:
                exec_sig = f"TTP LOCK @ {stop_p:.4f}"
                status_color = "green"
                sig_code = "TTP"
            else:
                exec_sig = f"V POZICII (SL {stop_p:.4f})" if stop_p > 0 else "V POZICII"
                status_color = "orange"
                sig_code = "HOLD"
        elif buy_signal and not exit_only_for_active:
            if not rsi_enabled and trend_ma_enabled:
                exec_sig = f"{trend_ma_type}({trend_ma_len}) BUY [{candle_mode_tag}]"
            else:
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

        if not rsi_enabled and trend_ma_enabled:
            buy_zone_label = matched_buy_zone
        else:
            buy_zone_label = f"{matched_buy_zone} ({matched_buy_level:.0f})" if matched_buy_zone else ""

        return {
            "buy": False if exit_only_for_active else buy_signal,
            "buy_zone": buy_zone_label,
            "sell": sell_signal,
            "sell_reason": sell_reason,
            "block_reason": block_reason,
            "signal_note": signal_note,
            "signal_candle_ts": signal_candle_ts,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "buy_zone": "", "sell": False, "sell_reason": "", "block_reason": "", "signal_note": "CHYBA", "signal_candle_ts": ""}


async def evaluate_strategy(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_strategy_sync, symbol, bar_tf, exit_only_for_active)


# ==============================================================================
# VYKONAVANIE OBCHODOV (EXEKUCIA NAKUPU A PREDAJA NA OKX DEMO UCTE)
# ==============================================================================

async def wait_for_okx_order_terminal(symbol: str, ord_id: str, timeout_sec: float = 12.0) -> dict:
    """Overi skutocny stav objednavky; pri timeout zrusí nevyplneny zvysok a znovu overi stav."""
    deadline = time.time() + timeout_sec
    last = {}
    while time.time() < deadline:
        path = "/api/v5/trade/order?" + urllib.parse.urlencode({"instId": symbol, "ordId": ord_id})
        res = await okx_request("GET", path)
        if res.get("code") == "0" and res.get("data"):
            last = res["data"][0]
            state = str(last.get("state") or "").lower()
            if state in {"filled", "canceled"}:
                return last
        await asyncio.sleep(0.8)
    if last and str(last.get("state") or "").lower() in {"live", "partially_filled"}:
        # Pri timeout zrusime aj zvysok ciastocne vyplnenej objednavky.
        # Inak by na OKX mohla ostat ziva objednavka, ktoru APEX neeviduje.
        cancel_body = json.dumps({"instId": symbol, "ordId": ord_id})
        cancel_res = await okx_request("POST", "/api/v5/trade/cancel-order", cancel_body)
        cancel_items = cancel_res.get("data") or []
        if str(cancel_res.get("code")) != "0" or (cancel_items and str(cancel_items[0].get("sCode") or "0") != "0"):
            log_event(f"KRITICKE: nepodarilo sa potvrdit zrusenie zvysku objednavky {symbol}/{ord_id}; stav sa musi rucne overit.", persist=True)
        for _ in range(10):
            path = "/api/v5/trade/order?" + urllib.parse.urlencode({"instId": symbol, "ordId": ord_id})
            res = await okx_request("GET", path)
            if res.get("code") == "0" and res.get("data"):
                last = res["data"][0]
                if str(last.get("state") or "").lower() in {"filled", "canceled"}:
                    break
            await asyncio.sleep(0.8)
    return last


def _order_item_accepted(response: dict) -> tuple[bool, str]:
    if str(response.get("code")) != "0":
        return False, str(response.get("msg") or f"OKX code={response.get('code')}")
    items = response.get("data") or []
    if not items:
        return False, "OKX vratil prazdne data bez ordId"
    item = items[0]
    subcode = str(item.get("sCode") or "0")
    if subcode != "0":
        return False, str(item.get("sMsg") or f"OKX sCode={subcode}")
    if not str(item.get("ordId") or "").strip():
        return False, "OKX nepotvrdil ordId"
    return True, "accepted"


def _check_rsi_hma_green_now_impl(symbol: str) -> tuple[bool, str]:
    """Tesne pred BUY znovu overi povinnu HMA poistku na uzavretej sviecke.

    Pouziva rovnaky timeframe, zdroj, dlzku, sklon, HA/normal rezim a pravidlo
    polohy ceny ako hlavne vyhodnotenie strategie. Pri chybajucich datach zlyha
    bezpecne: nakup nepovoli.
    """
    tf = str(CURRENT_TIMEFRAME or "15m").lower().strip()
    ma_len = max(2, min(500, int(safe_float(SETTINGS.get("trend_ma_len"), 65))))
    ma_src = str(SETTINGS.get("trend_ma_src", "close")).lower().strip()
    slope_bars = max(1, min(10, int(safe_float(SETTINGS.get("trend_ma_slope_bars"), 1))))
    require_price_pos = bool(SETTINGS.get("trend_ma_require_price_pos", True))
    use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
    strategy_mode = str(SETTINGS.get("strategy_mode", "RSI")).upper().strip()
    if strategy_mode == "RSI" and not bool(SETTINGS.get("hma_rsi_filter_enabled", True)):
        return True, "RSI režim: HMA nákupná poistka je vypnutá"
    only_conf = (strategy_mode == "HMA") or bool(SETTINGS.get("rsi_only_confirmed", True))
    min_needed = max(35, ma_len + slope_bars + 15)

    res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={tf}&limit=300")
    if res.get("code") != "0" or not res.get("data"):
        return False, "HMA poistka: nepodarilo sa obnovit trhove data"
    candles = list(reversed(res["data"]))
    if only_conf:
        candles = [c for c in candles[:-1] if len(c) <= 8 or str(c[8]) == "1"]
    if len(candles) < min_needed:
        return False, "HMA poistka: nedostatok uzavretych sviecok"

    info = compute_trend_ma_pro_series(
        candles, ma_type="HMA", ma_len=ma_len, ma_src=ma_src,
        slope_bars=slope_bars, require_price_pos=require_price_pos,
        use_neutral_zone=True, use_ha=use_ha,
    )
    if not info.get("ready") or int(info.get("trend_state", 0)) != 1:
        return False, f"HMA poistka: HMA({ma_len}) je {info.get('color_label', 'NEUTRAL')} – BUY zablokovany"

    # V čistej HMA stratégii nesmie ani manuálny/sekundárny BUY obísť
    # ochranu nového cyklu po prepnutí RSI -> HMA.
    if strategy_mode == "HMA":
        coin_key = symbol.split("-")[0]
        if not bool(HMA_CYCLE_RESET_SEEN.get(coin_key, False)):
            return False, (
                f"HMA nový cyklus ešte nie je potvrdený pre {coin_key}: "
                f"najprv čakám na uzavretie pod HMA({ma_len}) alebo červenú HMA"
            )

    # Pôvodná doplnková 15M HMA poistka pre 3m/5m ostáva zachovaná.
    if tf in {"3m", "5m"}:
        ok_15m, msg_15m = _check_15m_hma_green_filter(
            symbol, ma_len, ma_src, slope_bars, require_price_pos, use_ha, only_conf
        )
        if not ok_15m:
            return False, msg_15m
    return True, f"HMA({ma_len}) ZELENA – posledna kontrola pred BUY"


def _check_rsi_hma_green_now_sync(symbol: str) -> tuple[bool, str]:
    try:
        return _check_rsi_hma_green_now_impl(symbol)
    except Exception as exc:
        return False, f"HMA poistka: chyba pri overeni ({type(exc).__name__}: {exc})"


async def execute_autonomous_buy(okx_symbol: str, source: str = "AUTO", signal_candle_ts: str = "", buy_zone: str = ""):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_EXECUTED_SIGNAL_CANDLE_TS
    async with trade_lock:
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0]
        now_ts = time.time()
        max_allowed = int(SETTINGS.get("max_parallel", 4))

        if coin_name in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_allowed:
            return
        if signal_candle_ts and LAST_EXECUTED_SIGNAL_CANDLE_TS.get(coin_name) == signal_candle_ts:
            return

        # Druha, cerstva kontrola HMA priamo v exekucnej funkcii. Manualny BUY
        # tiez nemoze obist povinnu HMA poistku.
        hma_ok, hma_message = await asyncio.to_thread(_check_rsi_hma_green_now_sync, okx_symbol)
        if not hma_ok:
            log_event(f"BUY {okx_symbol} zablokovany pred odoslanim: {hma_message}.", persist=True)
            return
        log_event(f"BUY kontrola {okx_symbol}: {hma_message}.")

        free_capital = await fetch_account_capital("USDC", force_refresh=True)
        budget_cap = max(5.0, safe_float(SETTINGS.get("max_budget_cap"), 1000.0))

        # Tvrdý limit na JEDEN nákup. Compounding nesmie tento strop obísť.
        # OKX SPOT market buy s tgtCcy=quote_ccy zadáva priamo sumu USDC,
        # nie množstvo coinov, takže pohyb ceny medzi výpočtom a fillom
        # nemení zadanú quote sumu. Rezerva pokrýva poplatok a drobnú odchýlku.
        configured_fee_rate = max(0.0, safe_float(SETTINGS.get("taker_fee_pct"), 0.10)) / 100.0
        fee_reserve_rate = max(configured_fee_rate, 0.005)  # najmenej 0,50 % na poplatok
        execution_reserve_rate = 0.005  # ďalších 0,50 % bezpečnostná rezerva
        total_cost_factor = 1.0 + fee_reserve_rate + execution_reserve_rate
        spendable_quote = min(budget_cap, free_capital) / total_cost_factor
        quote_order_amount = math.floor(spendable_quote * 100.0) / 100.0

        if quote_order_amount < 5.0:
            log_event(
                f"Nedostatok dostupných USDC na bezpečný BUY {okx_symbol}: "
                f"voľné {free_capital:.2f}, limit {budget_cap:.2f} USDC.",
                persist=True,
            )
            return

        ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={okx_symbol}")
        if ticker_res.get("code") != "0" or not ticker_res.get("data"):
            log_event(f"Nepodarilo sa ziskat live cenu pre {okx_symbol}")
            return

        current_price = safe_float(ticker_res["data"][0]["last"])
        if current_price <= 0:
            return

        # Pred odoslaním overíme, že odhadované množstvo spĺňa minSz burzy.
        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        estimated_base_amount = quote_order_amount / current_price
        if estimated_base_amount + 1e-12 < min_sz:
            log_event(
                f"BUY {okx_symbol} zablokovaný: suma {quote_order_amount:.2f} USDC "
                f"nedosahuje minimálne množstvo burzy ({min_sz} {coin_name}).",
                persist=True,
            )
            return
        formatted_quote_sz = f"{quote_order_amount:.2f}"

        # Posledna kontrola tesne pred API POST; ak sa trend medzi vypoctom
        # rozpoctu a odoslanim zmenil, objednavku neposielame.
        hma_ok, hma_message = await asyncio.to_thread(_check_rsi_hma_green_now_sync, okx_symbol)
        if not hma_ok:
            log_event(f"BUY {okx_symbol} zablokovany tesne pred OKX objednavkou: {hma_message}.", persist=True)
            return

        order_body = json.dumps({
            "instId": okx_symbol, "tdMode": "cash", "side": "buy",
            "ordType": "market", "tgtCcy": "quote_ccy", "sz": formatted_quote_sz,
            "banAmend": True,
        })
        order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
        accepted, err_msg = _order_item_accepted(order_res)
        if not accepted:
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
            log_event(f"Par {okx_symbol} odmietnuty: {err_msg}; odpoved={json.dumps(order_res, ensure_ascii=False)[:700]} - pauza {int(DEMO_REJECTED_COOLDOWN_SEC // 60)} min.", persist=True)
            return

        order_id = tax_record_order(order_res, okx_symbol, "buy", formatted_quote_sz, source)
        if not order_id:
            log_event(f"KRITICKE: BUY {okx_symbol} prijaty OKX, ale chyba ordId; pozastavujem dalsi nakup tohto paru.", persist=True)
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
            return
        order_state = await wait_for_okx_order_terminal(okx_symbol, order_id)
        await sync_order_fills(order_id, okx_symbol)
        if str(order_state.get("state") or "").lower() not in {"filled", "canceled"}:
            log_event(f"KRITICKE: BUY {okx_symbol}/{order_id} nema potvrdeny konecny stav ({order_state.get('state','neznamy')}); dalsie nakupy paru pozastavene.", persist=True)
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
            return
        coin_amount = safe_float(order_state.get("accFillSz"), 0.0)
        avg_fill_price = safe_float(order_state.get("avgPx"), 0.0)
        if coin_amount <= 0 or avg_fill_price <= 0:
            log_event(f"BUY {okx_symbol}/{order_id}: bez potvrdeneho fillu (stav={order_state.get('state','neznamy')}); lokalnu poziciu nevytvaram.", persist=True)
            return
        current_price = avg_fill_price
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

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
        HMA_WAS_RED_AFTER_EXIT[coin_name] = False
        # Po potvrdenom BUY sa čaká na nový reset až po ďalšom predaji.
        HMA_CYCLE_RESET_SEEN[coin_name] = False

        zone_suffix = f" · {buy_zone}" if buy_zone else ""
        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "ttp_active": False,
            "be_active": False,
            "be_stop_price": 0.0,
            "candle_sl_active": candle_sl_active,
            "candle_sl_stop_price": initial_stop if candle_sl_active else 0.0,
            "candle_sl_lookback": candle_sl_lookback,
            "active_stop_price": initial_stop,
            "amount": coin_amount,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "bought_at": get_sk_time_str(),
            "bought_at_ts": int(time.time()),
            "entry_order_id": order_id,
            "market_pair": okx_symbol,
            "invested_usdc": actual_spent_usdc,
            "entry_fee_usdc": entry_fee_est,
            "est_total_fee_usdc": total_fee_est,
            "gross_pnl_pct": 0.0,
            "gross_pnl_usdc": 0.0,
            "live_pnl_pct": round(init_net_pct, 3),
            "live_pnl_usdc": round(init_net_usdc, 4),
            "tf": CURRENT_TIMEFRAME,
            "candle_mode": mode_label,
            "source": source,
            "buy_zone": buy_zone,
            "signal_candle_ts": signal_candle_ts,
        }
        save_persistent_data()

        sl_info = ""
        if candle_sl_active and initial_stop > 0:
            sl_info = f" | Knot SL ({candle_sl_lookback}sv {mode_label}): {initial_stop:.4f}"
        elif initial_stop > 0:
            sl_info = f" | SL: {initial_stop:.4f}"

        log_event(
            f"NAKUP [{source}{zone_suffix}] [{CURRENT_TIMEFRAME}/{mode_label}]: {okx_symbol} @ {current_price:.4f} {ACTIVE_BALANCE_CCY} | "
            f"Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}{sl_info}",
            persist=True,
        )
        send_telegram_msg(
            "\n".join([
                f"<b>NAKUP [{source}{zone_suffix} · {CURRENT_TIMEFRAME}/{mode_label}]</b>",
                f"<b>Par:</b> {okx_symbol}",
                f"<b>Vstup:</b> {current_price:.4f}",
                f"<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}",
            ])
        )


async def fetch_coin_available_balance(coin_ccy: str) -> float | None:
    try:
        res = await okx_request("GET", f"/api/v5/account/balance?ccy={coin_ccy.upper()}")
        if res.get("code") == "0":
            for acc in res.get("data", []):
                for item in acc.get("details", []):
                    if str(item.get("ccy", "")).upper() == coin_ccy.upper():
                        return safe_float(item.get("availBal"), 0.0)
            return 0.0
    except Exception:
        pass
    return None


async def reconcile_restored_positions() -> bool:
    """Fail-safe kontrola ulozenych pozicii proti dostupnym OKX zostatkom pri starte.

    Pri nezhode pozicie automaticky nemaže ani neupravuje; zastavi nove obchody,
    aby bot neotváral ďalšie pozície, kým sa nezrovnalosť nevyrieši.
    """
    global IS_BOT_ACTIVE
    # Po restarte nesmie bot pokračovať, ak na OKX ostali živé spot objednávky.
    pending_res = await okx_request("GET", "/api/v5/trade/orders-pending?instType=SPOT")
    if pending_res.get("code") != "0":
        IS_BOT_ACTIVE = False
        log_event(f"KRITICKE STARTUP: neviem overit otvorene objednavky OKX ({pending_res.get('msg','API chyba')}); bot pozastaveny.", persist=True)
        save_persistent_data()
        return False
    pending = pending_res.get("data") or []
    if pending:
        IS_BOT_ACTIVE = False
        ids = ", ".join(str(x.get("instId") or x.get("ordId") or "? ") for x in pending[:10])
        log_event(f"KRITICKE STARTUP: OKX ma {len(pending)} otvorenych spot objednavok ({ids}). Automaticky ich nerusim; bot pozastaveny na rucnu kontrolu.", persist=True)
        save_persistent_data()
        return False
    if not ACTIVE_TRADES:
        return True
    ok = True
    for coin, trade in list(ACTIVE_TRADES.items()):
        expected = safe_float(trade.get("amount"), 0.0)
        min_sz = safe_float(trade.get("min_sz"), 0.0)
        actual = await fetch_coin_available_balance(coin)
        if actual is None:
            ok = False
            log_event(f"KRITICKE STARTUP: neviem overit zostatok {coin} na OKX; poziciu ponechavam a pozastavujem obchodovanie.", persist=True)
            continue
        tolerance = max(min_sz * 0.51, expected * 0.01, 1e-10)
        if expected <= 0 or actual + tolerance < expected:
            ok = False
            log_event(f"KRITICKE STARTUP: nesulad pozicie {coin}: APEX eviduje {expected:.10f}, OKX available {actual:.10f}. Poziciu nemenim; nove obchody sa pozastavia do kontroly.", persist=True)
        elif actual + tolerance < expected + min_sz:
            # Len upozornenie: dostupný zostatok je približne rovnaký ako evidovaný.
            log_event(f"STARTUP kontrola {coin}: OKX available {actual:.10f}, APEX eviduje {expected:.10f}.", persist=True)
    if not ok:
        IS_BOT_ACTIVE = False
        save_persistent_data()
        log_event("BOT POZASTAVENY: po restarte sa nepodarilo bezpečne zosúladiť všetky uložené pozície s OKX.", persist=True)
    else:
        log_event(f"STARTUP kontrola OK: {len(ACTIVE_TRADES)} obnovene pozicie zodpovedaju dostupnym zostatkom OKX.", persist=True)
    return ok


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
            ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
            curr_p = (
                safe_float(ticker_res["data"][0]["last"])
                if ticker_res.get("code") == "0" and ticker_res.get("data")
                else safe_float(trade.get("current_price"), trade["entry_price"])
            )

            lot_sz = trade.get("lot_sz", 0.01)
            min_sz = trade.get("min_sz", 0.01)
            sell_amount = safe_float(trade["amount"], 0.0)

            real_avail = await fetch_coin_available_balance(coin)
            if real_avail is not None:
                if real_avail < min_sz:
                    trade["sell_retry_after"] = now_ts + 300.0
                    log_event(f"POZOR: {symbol} ma na OKX dostupne iba {real_avail}, menej ako minSz {min_sz}. Poziciu NEODSTRAŇUJEM; vyzaduje kontrolu zostatku/dust.", persist=True)
                    save_persistent_data()
                    return
                sell_amount = min(sell_amount, real_avail)

            fmt_sz = format_amount(sell_amount, lot_sz, min_sz)
            if not fmt_sz:
                trade["sell_retry_after"] = now_ts + 300.0
                log_event(f"Predaj {symbol} zastaveny: mnozstvo {sell_amount} nespĺňa lotSz/minSz ({lot_sz}/{min_sz}); pozicia zostava evidovana.", persist=True)
                save_persistent_data()
                return

            order_body = json.dumps({
                "instId": symbol,
                "tdMode": "cash",
                "side": "sell",
                "ordType": "market",
                "sz": fmt_sz,
            })
            sell_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            accepted, err_msg = _order_item_accepted(sell_res)
            if not accepted:
                fail_cnt = int(trade.get("sell_fail_count", 0)) + 1
                trade["sell_fail_count"] = fail_cnt
                trade["sell_retry_after"] = now_ts + min(120.0, 5.0 * fail_cnt)
                log_event(f"Predaj {symbol} odmietnuty ({err_msg}) - pokus #{fail_cnt}; pozicia zostava sledovana.", persist=True)
                save_persistent_data()
                return

            order_id = tax_record_order(sell_res, symbol, "sell", fmt_sz, "EXIT")
            if not order_id:
                trade["sell_retry_after"] = now_ts + 30.0
                log_event(f"KRITICKE: SELL {symbol} prijaty, ale chyba ordId; pozicia zostava sledovana.", persist=True)
                save_persistent_data()
                return
            order_state = await wait_for_okx_order_terminal(symbol, order_id)
            await sync_order_fills(order_id, symbol)
            if str(order_state.get("state") or "").lower() not in {"filled", "canceled"}:
                trade["sell_retry_after"] = time.time() + 30.0
                log_event(f"KRITICKE: SELL {symbol}/{order_id} nema potvrdeny konecny stav ({order_state.get('state','neznamy')}); pozicia zostava sledovana.", persist=True)
                save_persistent_data()
                return
            sold_amount = safe_float(order_state.get("accFillSz"), 0.0)
            avg_sell_price = safe_float(order_state.get("avgPx"), 0.0)
            if sold_amount <= 0 or avg_sell_price <= 0:
                trade["sell_retry_after"] = time.time() + 30.0
                log_event(f"SELL {symbol}/{order_id}: bez potvrdeneho fillu (stav={order_state.get('state','neznamy')}); pozicia zostava sledovana.", persist=True)
                save_persistent_data()
                return
            curr_p = avg_sell_price
            # Po vykonani predaja znovu nacitame skutocny volny zostatok.
            # Rozdiel moze vzniknut fee v base mene alebo ciastocnym fillom.
            await asyncio.sleep(0.6)
            remaining = await fetch_coin_available_balance(coin)
            if remaining is None:
                trade["sell_retry_after"] = time.time() + 30.0
                log_event(f"KRITICKE: po SELL {symbol} neviem overit zvysny zostatok; poziciu ponechavam evidovanu.", persist=True)
                save_persistent_data()
                return
            if remaining >= min_sz:
                trade["amount"] = remaining
                trade["sell_fail_count"] = 0
                trade["sell_retry_after"] = time.time() + 2.0
                trade.pop("dust", None)
                log_event(f"Ciastocny SELL {symbol}: vyplnene {sold_amount:.8f}, na OKX zostava {remaining:.8f}; pozicia ostava otvorena.", persist=True)
                save_persistent_data()
                return
            if remaining > 0:
                trade["amount"] = remaining
                trade["dust"] = True
                trade["sell_retry_after"] = 0.0
                log_event(f"DUST {symbol}: po predaji zostalo {remaining:.10f}, menej ako minSz {min_sz}. Zostatok ponechavam evidovany; automaticky ho neodstranujem.", persist=True)
                save_persistent_data()
                return
            sell_ok = True
            if sell_candle_ts:
                LAST_EXECUTED_SELL_CANDLE_TS[coin] = sell_candle_ts
            gross_pnl_pct = ((curr_p - trade["entry_price"]) / trade["entry_price"]) * 100.0
            invested = safe_float(trade.get("invested_usdc"), trade["amount"] * trade["entry_price"])
            gross_pnl_usdc = invested * (gross_pnl_pct / 100.0)
            exit_val_usdc = max(0.0, invested + gross_pnl_usdc)
            _, _, total_fee_usdc = calc_simulated_fee_metrics(invested, exit_val_usdc)
            pnl_usdc = gross_pnl_usdc - total_fee_usdc
            pnl_pct = (pnl_usdc / invested * 100.0) if invested > 0 else 0.0
            result_square = "🟩" if pnl_usdc >= 0 else "🟥"

            record_closed_trade(
                symbol,
                pnl_pct,
                pnl_usdc,
                reason,
                gross_pnl_pct=gross_pnl_pct,
                gross_pnl_usdc=gross_pnl_usdc,
                fee_usdc=total_fee_usdc,
                persist=False,
                entry_ts=int(safe_float(trade.get("bought_at_ts"), 0)),
                exit_ts=int(time.time()),
                entry_price=safe_float(trade.get("entry_price"), 0.0),
                exit_price=curr_p,
                amount=safe_float(trade.get("amount"), 0.0),
            )
            LAST_TRADE_TIME[coin] = time.time()
            AWAITING_FRESH_BUY_AFTER_EXIT[coin] = True
            RSI_WAS_BELOW_BUY_LEVEL[coin] = False
            HMA_WAS_RED_AFTER_EXIT[coin] = False
            log_event(f"{result_square} Uzavreta pozicia ({reason}) pre {symbol} | Cisty PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)", persist=False)
            send_telegram_msg(
                "\n".join([
                    f"{result_square} <b>UZAVRETA POZICIA ({reason})</b>",
                    f"<b>Par:</b> {symbol}",
                    f"<b>Cisty PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)",
                ])
            )
        except Exception as e:
            log_event(f"Chyba pri zatvarani {symbol}: {e}")
        finally:
            if sell_ok and coin in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin]
                save_persistent_data()


# ==============================================================================
# SLUCKY NA POZADIE (MONITOR SL + 1% LOCK + TTP + RSI / TREND MA SELL & AUTONOMNY SKENER)
# ==============================================================================

async def positions_exit_monitor_loop():
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(2)
    while True:
        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                mode_lbl = "HA" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORM"
                sig_lbl = "RSI" if SETTINGS.get("rsi_enabled", True) else (f"{SETTINGS.get('trend_ma_type', 'HMA')}({SETTINGS.get('trend_ma_len', 65)})" if SETTINGS.get("trend_ma_enabled", False) else "BUY")
                CURRENT_STAGE = f"STAV: Bot aktivny ({CURRENT_TIMEFRAME}/{mode_lbl} · Max {SETTINGS.get('max_parallel', 4)}x). Cakam na {sig_lbl} signal..."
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
            be_enabled = bool(SETTINGS.get("be_enabled", False))
            be_activation_pct = max(0.05, min(10.0, safe_float(SETTINGS.get("be_activation_pct"), 0.50)))
            # BE always accounts for both entry and exit taker fees, independently of PnL display simulation.
            be_fee_rate = min(0.05, max(0.0, safe_float(SETTINGS.get("taker_fee_pct"), 0.10)) / 100.0)
            rsi_enabled = bool(SETTINGS.get("rsi_enabled", True))
            rsi_sell_exit_enabled = bool(SETTINGS.get("rsi_sell_exit_enabled", True))
            trend_ma_enabled = bool(SETTINGS.get("trend_ma_enabled", False))
            hma_rsi_red_exit_enabled = bool(SETTINGS.get("hma_rsi_red_exit_enabled", True))
            check_indicator_sell = (rsi_enabled and (rsi_sell_exit_enabled or hma_rsi_red_exit_enabled)) or (not rsi_enabled and trend_ma_enabled)

            for coin in list(ACTIVE_TRADES.keys()):
                if coin not in ACTIVE_TRADES:
                    continue
                trade = ACTIVE_TRADES[coin]
                if trade.get("dust", False):
                    # Zostatok pod minSz sa nesmie ticho zahodit ani opakovane predavat.
                    continue
                symbol = trade["market_pair"]

                ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
                current_price = (
                    safe_float(ticker_res["data"][0]["last"])
                    if ticker_res.get("code") == "0" and ticker_res.get("data")
                    else safe_float(trade.get("current_price"), trade["entry_price"])
                )
                if current_price <= 0 or coin not in ACTIVE_TRADES:
                    continue

                trade["current_price"] = current_price
                entry_p = safe_float(trade["entry_price"], current_price)
                prev_highest = safe_float(trade.get("highest_price"), entry_p)
                highest_p = max(prev_highest, current_price)
                trade["highest_price"] = highest_p

                gross_pnl_pct = ((current_price - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
                invested = safe_float(trade.get("invested_usdc"), trade["amount"] * entry_p)
                gross_pnl_usdc = invested * (gross_pnl_pct / 100.0)
                curr_val_usdc = max(0.0, invested + gross_pnl_usdc)
                entry_fee_u, _, total_fee_u = calc_simulated_fee_metrics(invested, curr_val_usdc)
                pnl_usdc = gross_pnl_usdc - total_fee_u
                pnl_pct = (pnl_usdc / invested * 100.0) if invested > 0 else 0.0

                trade["entry_fee_usdc"] = entry_fee_u
                trade["est_total_fee_usdc"] = total_fee_u
                trade["gross_pnl_pct"] = gross_pnl_pct
                trade["gross_pnl_usdc"] = gross_pnl_usdc
                trade["live_pnl_pct"] = pnl_pct
                trade["live_pnl_usdc"] = pnl_usdc

                ttp_active = bool(trade.get("ttp_active", False))
                state_changed = highest_p > prev_highest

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

                # Zakladna ochrana: povodny SL / Knot SL / TTP zostava zachovana.
                base_stop_price = 0.0
                ttp_stop_price = 0.0
                is_candle_sl = False
                if ttp_enabled and ttp_active:
                    floor_price = entry_p * (1.0 + ttp_lock_pct / 100.0)
                    trail_price = highest_p * (1.0 - ttp_trail_pct / 100.0)
                    ttp_stop_price = max(floor_price, trail_price)
                    base_stop_price = ttp_stop_price
                elif candle_sl_enabled:
                    saved_stop = safe_float(
                        trade.get("candle_sl_stop_price"),
                        safe_float(trade.get("active_stop_price"), 0.0),
                    )
                    if bool(trade.get("candle_sl_active", False)) and 0 < saved_stop < entry_p:
                        trade["candle_sl_stop_price"] = saved_stop
                        base_stop_price = saved_stop
                        is_candle_sl = True
                    elif sl_enabled:
                        base_stop_price = entry_p * (1.0 - sl_pct / 100.0)
                elif sl_enabled:
                    base_stop_price = entry_p * (1.0 - sl_pct / 100.0)

                # Break Even: prepinač povoľuje nové aktivácie; už aktivovaná ochrana zostáva pre danú pozíciu zachovaná.
                be_active = bool(trade.get("be_active", False))
                be_stop_price = 0.0
                if be_enabled and not be_active:
                    # Cena potrebna na dosiahnutie cieloveho cisteho zisku po vstupnom aj vystupnom poplatku.
                    be_trigger_price = (
                        entry_p * (1.0 + be_fee_rate) * (1.0 + be_activation_pct / 100.0)
                        / max(1e-9, (1.0 - be_fee_rate))
                    )
                    if highest_p >= be_trigger_price:
                        be_active = True
                        trade["be_active"] = True
                        # Ulozime vypocitanu BE cenu pri aktivacii, aby ju neskorsia zmena poplatku neposuvala.
                        be_stop_price = entry_p * (1.0 + be_fee_rate) / max(1e-9, (1.0 - be_fee_rate))
                        trade["be_stop_price"] = be_stop_price
                        state_changed = True
                        log_event(
                            f"BREAK EVEN AKTIVOVANY [{symbol}]: cisty zisk dosiahol +{be_activation_pct:.2f}% -> ochrana vstupnej ceny po poplatkoch.",
                            persist=False,
                        )
                if be_active:
                    be_stop_price = safe_float(trade.get("be_stop_price"), 0.0)
                    if be_stop_price <= 0:
                        be_stop_price = entry_p * (1.0 + be_fee_rate) / max(1e-9, (1.0 - be_fee_rate))
                        trade["be_stop_price"] = be_stop_price

                active_stop_price = max(base_stop_price, be_stop_price)
                prev_stop = safe_float(trade.get("active_stop_price"), 0.0)
                prev_stop_type = str(trade.get("active_stop_type", ""))
                trade["active_stop_price"] = active_stop_price
                trade["active_stop_type"] = (
                    "TTP" if ttp_stop_price > 0 and ttp_stop_price >= be_stop_price and ttp_stop_price >= base_stop_price
                    else "BE" if be_stop_price > 0 and be_stop_price >= base_stop_price
                    else "CANDLE_SL" if is_candle_sl and base_stop_price > 0
                    else "SL" if base_stop_price > 0
                    else "OFF"
                )
                if abs(active_stop_price - prev_stop) > 1e-9 or trade["active_stop_type"] != prev_stop_type or state_changed:
                    save_persistent_data()

                if active_stop_price > 0 and current_price <= active_stop_price:
                    stop_type = str(trade.get("active_stop_type", "SL"))
                    if stop_type == "TTP":
                        locked_gain_pct = ((active_stop_price - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
                        rsn = f"TTP Exit (+{locked_gain_pct:.2f}% lock / trail {ttp_trail_pct:.2f}%)"
                    elif stop_type == "BE":
                        rsn = f"Break Even (ochrana vstupu po poplatkoch @ {active_stop_price:.8f})"
                    elif stop_type == "CANDLE_SL":
                        lb_used = int(safe_float(trade.get("candle_sl_lookback"), candle_sl_lookback))
                        rsn = f"Knot SL ({lb_used}sv {mode_lbl} @ {active_stop_price:.4f})"
                    elif stop_type == "SL":
                        rsn = f"Stop-Loss (-{sl_pct:.2f}%)"
                    else:
                        rsn = ""
                    if rsn:
                        log_event(f"SIGNAL PREDAJA [{symbol}]: {rsn} -> odosielam predaj.")
                        await close_trade_position(coin, rsn)
                        continue

                if check_indicator_sell:
                    sig = await evaluate_strategy(symbol, bar_tf=tf_str, exit_only_for_active=True)
                    if sig.get("sell", False):
                        sell_rsn = sig.get("sell_reason") or "Indikator SELL signal"
                        log_event(f"SIGNAL PREDAJA [{symbol}]: {sell_rsn} -> odosielam predaj.")
                        await close_trade_position(coin, sell_rsn, sell_candle_ts=sig.get("signal_candle_ts", ""))
                        continue

                stop_type_lbl = str(trade.get("active_stop_type", "OFF"))
                ttp_tag = f" | {stop_type_lbl}: {active_stop_price:.4f}" if active_stop_price > 0 else ""
                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%{ttp_tag})"
                await asyncio.sleep(0.2)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(2)


async def autonomous_scanner_loop():
    await asyncio.sleep(3)
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    log_event(f"Autonomny RSI skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov ({mode_lbl} sviecky · Live OKX -> Demo ucet).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 4))
            can_buy_now = IS_BOT_ACTIVE and (len(ACTIVE_TRADES) < max_allowed)

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue
                coin_name = symbol.split("-")[0]
                now_ts = time.time()
                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    continue

                sig = await evaluate_strategy(symbol, bar_tf=tf_str, exit_only_for_active=False)

                if not can_buy_now or len(ACTIVE_TRADES) >= max_allowed or coin_name in ACTIVE_TRADES:
                    await asyncio.sleep(0.2)
                    continue

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 900)):
                    continue

                if sig.get("buy", False):
                    await execute_autonomous_buy(
                        symbol,
                        source="AUTO",
                        signal_candle_ts=sig.get("signal_candle_ts", ""),
                        buy_zone=sig.get("buy_zone", ""),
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_persistent_data()
    init_trade_history_db()
    try:
        create_trade_backup()
    except Exception as e:
        log_event(f"Tax Records: uvodna zaloha zlyhala: {e}")
    if ACTIVE_TRADES:
        log_event(f"Obnovenych {len(ACTIVE_TRADES)} otvorenych pozicii z pamate: {', '.join(ACTIVE_TRADES.keys())}", persist=True)
        await reconcile_restored_positions()
    await update_top_liquid_symbols()
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    log_event(f"APEX RSI LONG ENGINE ({len(TOP_LIQUID_SYMBOLS)} symbolov · {CURRENT_TIMEFRAME}/{mode_lbl} · Live data / Demo ucet) spusteny | Stav: {STATE_FILE}", persist=True)
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    tax_backup_task = asyncio.create_task(tax_backup_loop())
    tax_sync_task = asyncio.create_task(tax_sync_loop())
    send_telegram_msg(f"APEX RSI LONG ENGINE ({len(TOP_LIQUID_SYMBOLS)} symbolov · {CURRENT_TIMEFRAME}/{mode_lbl}) spusteny!")
    try:
        yield
    finally:
        save_persistent_data()
        for task in (monitor_task, scanner_task, updater_task, tax_backup_task, tax_sync_task):
            task.cancel()
        await asyncio.gather(monitor_task, scanner_task, updater_task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


# ==============================================================================
# API ENDPOINTY PRE OVLADANIE Z DASHBOARDU A TELEGRAMU
# ==============================================================================

@app.get("/api/tax/summary")
async def api_tax_summary(request: Request):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error", "message": "Nastav APEX_TAX_ACCESS_TOKEN v Render a posli ho v hlavicke X-APEX-TAX-TOKEN."}, status_code=401)
    return JSONResponse({"status": "success", "summary": tax_summary()})


@app.get("/api/tax/months")
async def api_tax_months(request: Request):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error"}, status_code=401)
    with _tax_db() as db:
        rows = db.execute("SELECT substr(fill_time,1,7) AS month, COUNT(*) AS fills, COUNT(DISTINCT ord_id) AS orders FROM fills WHERE length(fill_time)>=7 GROUP BY month ORDER BY month DESC").fetchall()
    return JSONResponse({"status": "success", "months": [dict(r) for r in rows]})


@app.get("/api/tax/fills")
async def api_tax_fills(request: Request, month: str = ""):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error"}, status_code=401)
    if month and (len(month) != 7 or month[4] != "-"):
        return JSONResponse({"status": "error", "message": "Mesiac musi mat format YYYY-MM."}, status_code=400)
    with _tax_db() as db:
        if month:
            rows = db.execute("SELECT * FROM fills WHERE substr(fill_time,1,7)=? ORDER BY fill_time DESC", (month,)).fetchall()
        else:
            rows = db.execute("SELECT * FROM fills ORDER BY fill_time DESC LIMIT 500",).fetchall()
    return JSONResponse({"status": "success", "fills": [dict(r) for r in rows]})


def _tax_csv_response(month: str = ""):
    with _tax_db() as db:
        if month:
            rows = db.execute("SELECT trade_id,ord_id,inst_id,side,fill_sz,fill_px,fee,fee_ccy,fill_time,gross_quote,net_base,net_quote FROM fills WHERE substr(fill_time,1,7)=? ORDER BY fill_time", (month,)).fetchall()
        else:
            rows = db.execute("SELECT trade_id,ord_id,inst_id,side,fill_sz,fill_px,fee,fee_ccy,fill_time,gross_quote,net_base,net_quote FROM fills ORDER BY fill_time",).fetchall()
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["tradeId", "ordId", "instId", "side", "fillSz_gross", "fillPx", "fee", "feeCcy", "fillTime", "grossQuote", "netBase_after_base_fee", "netQuote_after_quote_fee"])
    for row in rows:
        writer.writerow([row[k] for k in row.keys()])
    suffix = month if month else "all"
    return Response(content="\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="apex_trade_records_{suffix}.csv"'})


@app.get("/api/tax/export.csv")
async def api_tax_export_month(request: Request, month: str = ""):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error"}, status_code=401)
    if not month or len(month) != 7 or month[4] != "-":
        return JSONResponse({"status": "error", "message": "Zadaj mesiac YYYY-MM."}, status_code=400)
    return _tax_csv_response(month)


@app.get("/api/tax/export-all.csv")
async def api_tax_export_all(request: Request):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error"}, status_code=401)
    return _tax_csv_response()


@app.post("/api/tax/backup")
async def api_tax_backup(request: Request):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error"}, status_code=401)
    try:
        await sync_recent_trade_fills()
        result = create_trade_backup()
        return JSONResponse({"status": "success", "backup": result})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/api/tax/backup-download")
async def api_tax_backup_download(request: Request):
    if not _tax_auth_ok(request):
        return JSONResponse({"status": "error"}, status_code=401)
    if not os.path.exists(TRADE_DB_PATH):
        return JSONResponse({"status": "error", "message": "Databaza este neexistuje."}, status_code=404)
    with open(TRADE_DB_PATH, "rb") as f:
        payload = f.read()
    return Response(content=payload, media_type="application/vnd.sqlite3",
                    headers={"Content-Disposition": 'attachment; filename="apex_trade_history.sqlite3"'})


@app.post("/api/telegram-webhook")
async def telegram_webhook(request: Request):
    try:
        secret_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if WEBHOOK_SECRET and secret_hdr != WEBHOOK_SECRET:
            return JSONResponse({"status": "unauthorized"}, status_code=401)
        data = await request.json()
        incoming_chat_id = ""
        if "callback_query" in data:
            incoming_chat_id = str(data["callback_query"].get("message", {}).get("chat", {}).get("id", "")).strip()
        elif "message" in data:
            incoming_chat_id = str(data["message"].get("chat", {}).get("id", "")).strip()
        if TELEGRAM_CHAT_ID and incoming_chat_id and incoming_chat_id != TELEGRAM_CHAT_ID:
            return JSONResponse({"status": "forbidden"}, status_code=403)
        if "callback_query" in data:
            cb_data = data["callback_query"].get("data", "")
            if cb_data == "sell_now":
                await sell_now()
                send_telegram_msg("Rucny predaj aktivovany z Telegramu!")
            elif cb_data == "toggle_bot":
                await toggle_bot()
    except Exception as e:
        log_event(f"Chyba v Telegram webhooku: {e}")
    return {"status": "ok"}


@app.post("/api/toggle-bot")
async def toggle_bot():
    global IS_BOT_ACTIVE, CURRENT_STAGE
    IS_BOT_ACTIVE = not IS_BOT_ACTIVE
    status_str = "aktivny" if IS_BOT_ACTIVE else "pozastaveny"
    CURRENT_STAGE = f"STAV: Bot je {status_str}."
    log_event(f"Prepinac bota: {status_str.upper()}", persist=True)
    return JSONResponse({"status": "success", "is_bot_active": IS_BOT_ACTIVE})


@app.post("/api/toggle-compounding")
async def toggle_compounding():
    SETTINGS["compounding_enabled"] = not SETTINGS.get("compounding_enabled", False)
    status_str = "ZAPNUTE" if SETTINGS["compounding_enabled"] else "VYPNUTE"
    log_event(f"Auto-Compounding: {status_str}", persist=True)
    return JSONResponse({"status": "success", "compounding_enabled": SETTINGS["compounding_enabled"]})


@app.post("/api/set-budget/{amount}")
async def set_budget(amount: int):
    if amount in ALLOWED_BUDGET_CAPS:
        SETTINGS["max_budget_cap"] = float(amount)
        save_persistent_data()
        log_event(f"Maximalny rozpocet zmeneny na: {amount} {ACTIVE_BALANCE_CCY}", persist=True)
        return JSONResponse({"status": "success", "max_budget_cap": amount})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota rozpoctu."})


@app.post("/api/set-parallel/{count}")
async def set_parallel(count: int):
    if count in [1, 2, 3, 4]:
        SETTINGS["max_parallel"] = count
        save_persistent_data()
        log_event(f"Maximalny pocet paralelnych obchodov zmeneny na: {count}", persist=True)
        return JSONResponse({"status": "success", "max_parallel": count})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota."})


@app.post("/api/set-tf/{tf_val}")
async def set_tf(tf_val: str):
    global CURRENT_TIMEFRAME, MARKET_SCANNER_CACHE
    tf_lower = tf_val.lower()
    if tf_lower in ALLOWED_TIMEFRAMES:
        CURRENT_TIMEFRAME = tf_val.upper()
        MARKET_SCANNER_CACHE.clear()
        log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME}", persist=True)
        return JSONResponse({"status": "success", "tf": CURRENT_TIMEFRAME})
    return JSONResponse({"status": "error", "message": "Neplatny casovy ramec."})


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

        previous_strategy_mode = str(SETTINGS.get("strategy_mode", "RSI")).upper().strip()
        requested_mode = str(p.get("strategy_mode", SETTINGS.get("strategy_mode", "RSI"))).upper().strip()
        if requested_mode not in {"RSI", "HMA"}:
            requested_mode = "RSI"
        # Ak starší klient pošle iba RSI prepínač, zachováme kompatibilitu.
        if "strategy_mode" not in p and "rsi_enabled" in p:
            requested_mode = "RSI" if bool(p.get("rsi_enabled")) else "HMA"
        if requested_mode != previous_strategy_mode:
            # Každé prepnutie režimu začne pre HMA nové sledovanie cyklu.
            # Mapa ostane prázdna, takže žiadny token nekúpi, kým nepreukáže reset.
            HMA_CYCLE_RESET_SEEN.clear()
            log_event(
                f"Zmena stratégie {previous_strategy_mode} -> {requested_mode}: "
                f"HMA nákupný cyklus resetovaný pre všetky tokeny.",
                persist=False,
            )
        SETTINGS["strategy_mode"] = requested_mode
        SETTINGS["rsi_enabled"] = requested_mode == "RSI"
        SETTINGS["trend_ma_enabled"] = requested_mode == "HMA"
        SETTINGS["rsi_len"] = max(2, min(100, int(p.get("rsi_len", SETTINGS["rsi_len"]))))
        SETTINGS["rsi_buy1_enabled"] = bool(p.get("rsi_buy1_enabled", SETTINGS.get("rsi_buy1_enabled", True)))
        SETTINGS["rsi_buy1_level"] = max(5.0, min(100.0, float(p.get("rsi_buy1_level", SETTINGS.get("rsi_buy1_level", 30.0)))))
        SETTINGS["rsi_buy2_enabled"] = bool(p.get("rsi_buy2_enabled", SETTINGS.get("rsi_buy2_enabled", True)))
        SETTINGS["rsi_buy2_level"] = max(5.0, min(100.0, float(p.get("rsi_buy2_level", SETTINGS.get("rsi_buy2_level", 40.0)))))
        SETTINGS["rsi_buy3_enabled"] = bool(p.get("rsi_buy3_enabled", SETTINGS.get("rsi_buy3_enabled", True)))
        SETTINGS["rsi_buy3_level"] = max(5.0, min(100.0, float(p.get("rsi_buy3_level", SETTINGS.get("rsi_buy3_level", 50.0)))))
        SETTINGS["rsi_buy_level"] = SETTINGS["rsi_buy2_level"]
        SETTINGS["rsi_sell_level"] = max(10.0, min(100.0, float(p.get("rsi_sell_level", SETTINGS["rsi_sell_level"]))))
        SETTINGS["rsi_only_confirmed"] = bool(p.get("rsi_only_confirmed", SETTINGS["rsi_only_confirmed"]))
        SETTINGS["rsi_sell_exit_enabled"] = bool(p.get("rsi_sell_exit_enabled", SETTINGS["rsi_sell_exit_enabled"]))
        SETTINGS["require_fresh_buy_after_exit"] = bool(p.get("require_fresh_buy_after_exit", SETTINGS.get("require_fresh_buy_after_exit", True)))
        SETTINGS["rsi_sell_exit_migrated_v2"] = True
        SETTINGS["rsi_smooth_enabled"] = bool(p.get("rsi_smooth_enabled", SETTINGS.get("rsi_smooth_enabled", False)))
        req_smooth_type = str(p.get("rsi_smooth_type", SETTINGS.get("rsi_smooth_type", "EMA"))).upper().strip()
        if req_smooth_type in {"EMA", "RMA", "SMA"}:
            SETTINGS["rsi_smooth_type"] = req_smooth_type
        SETTINGS["rsi_smooth_len"] = max(1, min(30, int(p.get("rsi_smooth_len", SETTINGS.get("rsi_smooth_len", 3)))))

        # HMA nastavenia sú spoločné pre HMA stratégiu a HMA poistky v RSI režime.
        SETTINGS["hma_rsi_filter_enabled"] = bool(p.get("hma_rsi_filter_enabled", SETTINGS.get("hma_rsi_filter_enabled", True)))
        SETTINGS["hma_rsi_red_exit_enabled"] = bool(p.get("hma_rsi_red_exit_enabled", SETTINGS.get("hma_rsi_red_exit_enabled", True)))
        # V tejto verzii sú poistka aj samostatný režim striktne HMA.
        SETTINGS["trend_ma_type"] = "HMA"
        SETTINGS["trend_ma_len"] = max(2, min(500, int(p.get("trend_ma_len", SETTINGS.get("trend_ma_len", 65)))))
        req_tma_src = str(p.get("trend_ma_src", SETTINGS.get("trend_ma_src", "close"))).lower().strip()
        if req_tma_src in {"close", "open", "high", "low", "hl2", "hlc3", "ohlc4"}:
            SETTINGS["trend_ma_src"] = req_tma_src
        SETTINGS["trend_ma_slope_bars"] = max(1, min(10, int(p.get("trend_ma_slope_bars", SETTINGS.get("trend_ma_slope_bars", 1)))))
        SETTINGS["trend_ma_require_price_pos"] = bool(p.get("trend_ma_require_price_pos", SETTINGS.get("trend_ma_require_price_pos", True)))
        SETTINGS["trend_ma_use_neutral"] = bool(p.get("trend_ma_use_neutral", SETTINGS.get("trend_ma_use_neutral", False)))

        if "operator_notes" in p:
            SETTINGS["operator_notes"] = str(p.get("operator_notes") or "")[:4000]

        SETTINGS["sl_enabled"] = bool(p.get("sl_enabled", SETTINGS["sl_enabled"]))
        SETTINGS["sl_pct"] = max(0.05, min(50.0, float(p.get("sl_pct", SETTINGS["sl_pct"]))))
        SETTINGS["candle_sl_enabled"] = bool(p.get("candle_sl_enabled", SETTINGS.get("candle_sl_enabled", False)))
        SETTINGS["candle_sl_lookback"] = max(1, min(3, int(p.get("candle_sl_lookback", SETTINGS.get("candle_sl_lookback", 2)))))
        SETTINGS["ttp_enabled"] = bool(p.get("ttp_enabled", SETTINGS["ttp_enabled"]))
        SETTINGS["ttp_lock_pct"] = max(0.05, min(50.0, float(p.get("ttp_lock_pct", SETTINGS["ttp_lock_pct"]))))
        SETTINGS["ttp_trail_pct"] = max(0.05, min(25.0, float(p.get("ttp_trail_pct", SETTINGS["ttp_trail_pct"]))))
        SETTINGS["be_enabled"] = bool(p.get("be_enabled", SETTINGS.get("be_enabled", False)))
        SETTINGS["be_activation_pct"] = max(0.05, min(10.0, float(p.get("be_activation_pct", SETTINGS.get("be_activation_pct", 0.50)))))

        if prev_mode != SETTINGS["candle_type"]:
            MARKET_SCANNER_CACHE.clear()

        mode_lbl = "HEIKIN-ASHI" if SETTINGS["candle_type"] == "heikin_ashi" else "NORMALNE"
        b1_lbl = f"{SETTINGS['rsi_buy1_level']}" if SETTINGS["rsi_buy1_enabled"] else "OFF"
        b2_lbl = f"{SETTINGS['rsi_buy2_level']}" if SETTINGS["rsi_buy2_enabled"] else "OFF"
        b3_lbl = f"{SETTINGS['rsi_buy3_level']}" if SETTINGS["rsi_buy3_enabled"] else "OFF"
        csl_lbl = f"{SETTINGS['candle_sl_lookback']}sv ({'ON' if SETTINGS['candle_sl_enabled'] else 'OFF'})"
        tma_lbl = f"{SETTINGS['trend_ma_type']}({SETTINGS['trend_ma_len']}) | Režim: {SETTINGS['strategy_mode']}"
        save_persistent_data()
        log_event(
            f"Strategia & nastavenia ulozene | Sviecky: {mode_lbl} | RSI ({'ON' if SETTINGS['rsi_enabled'] else 'OFF'}) ({SETTINGS['rsi_len']}) Buy1>{b1_lbl} / Buy2>{b2_lbl} / Buy3>{b3_lbl} / Sell<{SETTINGS['rsi_sell_level']} "
            f"(Exit: {'ON' if SETTINGS['rsi_sell_exit_enabled'] else 'OFF'}) | Trend MA: {tma_lbl} | SL: {SETTINGS['sl_pct']}% ({'ON' if SETTINGS['sl_enabled'] else 'OFF'}) | Knot SL: {csl_lbl} | "
            f"TTP Lock: {SETTINGS['ttp_lock_pct']}% / Trail: {SETTINGS['ttp_trail_pct']}% ({'ON' if SETTINGS['ttp_enabled'] else 'OFF'}) | "
            f"BE: +{SETTINGS['be_activation_pct']:.2f}% ({'ON' if SETTINGS['be_enabled'] else 'OFF'})",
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


@app.get("/api/download-logs-24h")
async def download_logs_24h():
    _prune_old_logs()
    now_dt = get_sk_now()
    stats = calculate_stats()
    source_entries = SYSTEM_LOG_24H_ENTRIES if SYSTEM_LOG_24H_ENTRIES else SYSTEM_LOG_ENTRIES
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    b1_lbl = f"{SETTINGS.get('rsi_buy1_level', 30.0)}" if SETTINGS.get("rsi_buy1_enabled", True) else "OFF"
    b2_lbl = f"{SETTINGS.get('rsi_buy2_level', 40.0)}" if SETTINGS.get("rsi_buy2_enabled", True) else "OFF"
    b3_lbl = f"{SETTINGS.get('rsi_buy3_level', 50.0)}" if SETTINGS.get("rsi_buy3_enabled", True) else "OFF"
    tma_lbl = f"{SETTINGS.get('trend_ma_type', 'HMA')}({SETTINGS.get('trend_ma_len', 65)}) ({'ON' if SETTINGS.get('trend_ma_enabled', False) else 'OFF'})"

    header_lines = [
        "======================================================================",
        "APEX RSI LONG ENGINE — EXPORT LOGOV (POSLEDNYCH 24 HODIN)",
        f"Vygenerovane: {now_dt.strftime('%Y-%m-%d %H:%M:%S')} (Europe/Bratislava)",
        f"Stav motora: {'ACTIVE' if IS_BOT_ACTIVE else 'PAUSED'} | TF: {CURRENT_TIMEFRAME} | Sviecky: {mode_lbl} | Zostatok: {_BALANCE_CACHE.get('USDC', (0, 0.0, ACTIVE_BALANCE_CCY))[1]:.2f} {ACTIVE_BALANCE_CCY}",
        f"Statistiky: Obchodov={stats['total_trades']} ({stats['wins']}W/{stats['losses']}L) | WinRate={stats['win_rate']}% | Net PnL={stats['total_pnl']:+.2f} $",
        f"Nastavenia: Sviecky={mode_lbl} | RSI ({'ON' if SETTINGS.get('rsi_enabled', True) else 'OFF'}) ({SETTINGS['rsi_len']}) Buy1>{b1_lbl} / Buy2>{b2_lbl} / Buy3>{b3_lbl} / Sell<{SETTINGS['rsi_sell_level']} (SellExit={'ON' if SETTINGS['rsi_sell_exit_enabled'] else 'OFF'}) | TrendMA={tma_lbl} | SL={SETTINGS['sl_pct']}% ({'ON' if SETTINGS['sl_enabled'] else 'OFF'}) | Knot SL={SETTINGS.get('candle_sl_lookback', 2)}sv ({'ON' if SETTINGS.get('candle_sl_enabled', False) else 'OFF'}) | TTP Lock={SETTINGS['ttp_lock_pct']}% / Trail={SETTINGS['ttp_trail_pct']}% ({'ON' if SETTINGS['ttp_enabled'] else 'OFF'})",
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
    async with trade_lock:
        cnt = len(ACTIVE_TRADES)
        ACTIVE_TRADES.clear()
        save_persistent_data()
        log_event(f"Vycistene zaseknute otvorene pozicie ({cnt}x).", persist=True)
        return JSONResponse({"status": "success", "cleared": cnt})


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
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_LOG_PRUNE_STR = get_sk_time_str()
    log_event("Aktualne logy v okne precistene (24h archiv zachovany).", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/manual-buy/{coin}")
async def manual_buy(coin: str):
    coin_upper = coin.upper().strip()
    if not coin_upper:
        return JSONResponse({"status": "error", "message": "Zadaj nazov mince."})
    okx_symbol = f"{coin_upper}-USDC"
    if okx_symbol in EXCLUDED_SYMBOLS:
        return JSONResponse({"status": "error", "message": f"Par {okx_symbol} je vyluceny."})
    if coin_upper in ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": f"Pozicia {okx_symbol} uz je otvorena."})
    if len(ACTIVE_TRADES) >= int(SETTINGS.get("max_parallel", 4)):
        return JSONResponse({"status": "error", "message": "Dosiahnuty limit paralelnych pozicii."})
    await execute_autonomous_buy(okx_symbol, source="MANUAL")
    if coin_upper in ACTIVE_TRADES:
        return JSONResponse({"status": "success", "symbol": okx_symbol})
    return JSONResponse({"status": "error", "message": f"Nakup {okx_symbol} sa nepodarilo vykonat (pozri logy)."})


@app.post("/api/sell-coin/{coin}")
async def sell_single_coin(coin: str):
    coin_upper = coin.upper().strip()
    if coin_upper not in ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": f"Pozicia {coin_upper} nie je otvorena."})
    symbol = ACTIVE_TRADES[coin_upper]["market_pair"]
    await close_trade_position(coin_upper, f"Rucny predaj ({symbol})")
    return JSONResponse({"status": "success", "sold": symbol})


@app.post("/api/sell-now")
async def sell_now():
    if not ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": "Ziadna aktivna pozicia na predaj."})
    sold = []
    for coin in list(ACTIVE_TRADES.keys()):
        if coin not in ACTIVE_TRADES:
            continue
        symbol = ACTIVE_TRADES[coin]["market_pair"]
        await close_trade_position(coin, "Rucny okamzity predaj (Emergency)")
        sold.append(symbol)
    return JSONResponse({"status": "success", "sold": sold})




# ==============================================================================
# GRAF APEX: OKX LIVE OHLCV + ROVNAKE INDIKATORY AKO OBCHODNY ENGINE
# ==============================================================================
@app.get("/api/chart/{coin}")
async def api_chart_data(coin: str):
    """Vráti OKX LIVE sviečky, HA/normalizované dáta a indikátory podľa aktívnych nastavení APEX."""
    coin = str(coin or "").upper().strip()
    if not re.fullmatch(r"[A-Z0-9]{2,20}", coin):
        return JSONResponse({"error": "Neplatný symbol."}, status_code=400)
    symbol = f"{coin}-USDC"
    tf = str(CURRENT_TIMEFRAME or "15m").lower()
    limit = 300
    try:
        res = await okx_public_request(
            f"/api/v5/market/candles?instId={urllib.parse.quote(symbol)}&bar={urllib.parse.quote(tf)}&limit={limit}"
        )
        if res.get("code") != "0" or not res.get("data"):
            return JSONResponse({"error": f"OKX LIVE nedodalo sviečky: {res.get('msg', 'bez dát')}"},
                                status_code=502)
        raw = list(reversed(res["data"]))
        use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
        if use_ha:
            candle_rows = compute_heikin_ashi_candles_data(raw)
        else:
            candle_rows = [{
                "ts": str(c[0]), "open": safe_float(c[1]), "high": safe_float(c[2]),
                "low": safe_float(c[3]), "close": safe_float(c[4]),
                "volume": safe_float(c[5]) if len(c) > 5 else 0.0,
            } for c in raw]

        # Sviečky sa zobrazujú všetky, indikátory však rešpektujú presne
        # pravidlo uzavretia sviečky použité obchodným enginom.
        confirmed_raw = [c for c in raw[:-1] if len(c) <= 8 or str(c[8]) == "1"]
        if len(confirmed_raw) < 10:
            confirmed_raw = raw[:-1] or raw
        hma_raw = confirmed_raw
        opens, highs, lows, closes, vols = _extract_ohlcv_series(hma_raw, use_ha=use_ha)
        hma_len = max(2, min(500, int(safe_float(SETTINGS.get("trend_ma_len"), 65))))
        hma_src = str(SETTINGS.get("trend_ma_src", "close")).lower()
        hma_slope = max(1, min(10, int(safe_float(SETTINGS.get("trend_ma_slope_bars"), 1))))
        hma_prices = _select_price_source(opens, highs, lows, closes, hma_src)
        hma_values = _ma_hma(hma_prices, hma_len)
        trend_states = [0] * len(closes)
        state = 0
        for i, val in enumerate(hma_values):
            prev_i = i - hma_slope
            if val is not None and prev_i >= 0 and hma_values[prev_i] is not None:
                rising = val > hma_values[prev_i]
                falling = val < hma_values[prev_i]
                bull = rising and (not bool(SETTINGS.get("trend_ma_require_price_pos", True)) or closes[i] >= val)
                bear = falling and (not bool(SETTINGS.get("trend_ma_require_price_pos", True)) or closes[i] <= val)
                if bull:
                    state = 1
                elif bear:
                    state = -1
                elif bool(SETTINGS.get("trend_ma_use_neutral", False)):
                    state = 0
            trend_states[i] = state

        strategy_mode = str(SETTINGS.get("strategy_mode", "RSI")).upper()
        only_confirmed = bool(SETTINGS.get("rsi_only_confirmed", True))
        rsi_raw = confirmed_raw if (strategy_mode == "HMA" or only_confirmed) else raw
        rsi_opens, rsi_highs, rsi_lows, rsi_closes, rsi_vols = _extract_ohlcv_series(rsi_raw, use_ha=use_ha)
        rsi_len = max(2, min(100, int(safe_float(SETTINGS.get("rsi_len"), 14))))
        rsi_values = _get_effective_rsi_series(rsi_closes, rsi_len)
        rsi_rows = compute_heikin_ashi_candles_data(rsi_raw) if use_ha else [
            {"ts": str(c[0])} for c in rsi_raw
        ]
        hma_rows = compute_heikin_ashi_candles_data(hma_raw) if use_ha else [
            {"ts": str(c[0])} for c in hma_raw
        ]
        candles_out = []
        hma_out = []
        rsi_out = []
        for row in candle_rows:
            ts = int(safe_float(row.get("ts"), 0) / 1000)
            if ts > 0:
                candles_out.append({
                    "time": ts, "open": row["open"], "high": row["high"],
                    "low": row["low"], "close": row["close"],
                })
        for i, row in enumerate(hma_rows):
            ts = int(safe_float(row.get("ts"), 0) / 1000)
            if ts > 0 and i < len(hma_values) and hma_values[i] is not None:
                hma_out.append({
                    "time": ts, "value": float(hma_values[i]),
                    "color": "#19d66b" if trend_states[i] == 1 else ("#ef4444" if trend_states[i] == -1 else "#a1a1aa"),
                })
        for i, row in enumerate(rsi_rows):
            ts = int(safe_float(row.get("ts"), 0) / 1000)
            if ts > 0 and i < len(rsi_values) and rsi_values[i] is not None:
                rsi_out.append({"time": ts, "value": float(rsi_values[i])})
        trend = compute_trend_ma_pro_series(
            hma_raw, ma_type="HMA", ma_len=hma_len, ma_src=hma_src,
            slope_bars=hma_slope,
            require_price_pos=bool(SETTINGS.get("trend_ma_require_price_pos", True)),
            use_neutral_zone=bool(SETTINGS.get("trend_ma_use_neutral", False)),
            use_ha=use_ha,
        )

        active_trade = ACTIVE_TRADES.get(coin)
        closed_for_symbol = [
            t for t in CLOSED_TRADES_HISTORY
            if str(t.get("symbol", "")).upper() in {coin, symbol}
        ]
        segments = []
        if active_trade:
            segments.append({
                "entry_ts": int(safe_float(active_trade.get("bought_at_ts"), 0)),
                "exit_ts": 0,
                "entry_price": safe_float(active_trade.get("entry_price"), 0.0),
                "exit_price": 0.0,
                "active": True,
                "reason": "OPEN",
            })
        for trade in reversed(closed_for_symbol):
            if safe_float(trade.get("entry_ts")) > 0 and safe_float(trade.get("exit_ts")) > 0:
                segments.append({
                    "entry_ts": int(safe_float(trade.get("entry_ts"))),
                    "exit_ts": int(safe_float(trade.get("exit_ts"))),
                    "entry_price": safe_float(trade.get("entry_price")),
                    "exit_price": safe_float(trade.get("exit_price")),
                    "active": False,
                    "reason": str(trade.get("reason", "EXIT")),
                })
        trade_levels = []
        if active_trade:
            for key, label, color in [
                ("entry_price", "ENTRY", "#19d66b"),
                ("current_price", "LIVE", "#ff9824"),
                ("active_stop_price", str(active_trade.get("active_stop_type") or "SL"), "#ef4444"),
                ("be_stop_price", "BE", "#38bdf8"),
            ]:
                value = safe_float(active_trade.get(key), 0.0)
                if value > 0:
                    trade_levels.append({"price": value, "title": label, "color": color})
            if bool(active_trade.get("ttp_active")):
                ttp_stop = safe_float(active_trade.get("ttp_stop_price"), 0.0)
                if ttp_stop > 0:
                    trade_levels.append({"price": ttp_stop, "title": "TTP", "color": "#c084fc"})
        return JSONResponse({
            "symbol": symbol, "timeframe": tf, "candle_mode": "HA" if use_ha else "NORMAL",
            "candles": candles_out, "hma": hma_out, "rsi": rsi_out,
            "hma_length": hma_len, "hma_color": trend.get("color_label", "NEUTRAL"),
            "rsi_length": rsi_len,
            "rsi_levels": [safe_float(SETTINGS.get("rsi_buy1_level"), 30),
                           safe_float(SETTINGS.get("rsi_buy2_level"), 40),
                           safe_float(SETTINGS.get("rsi_buy3_level"), 50)],
            "trade_segments": segments,
            "trade_levels": trade_levels,
            "active": bool(active_trade),
            "source": "OKX LIVE market candles",
        })
    except Exception as exc:
        log_event(f"Graf {symbol}: chyba načítania dát: {exc}")
        return JSONResponse({"error": "Chyba pri načítaní grafu."}, status_code=500)


HTML_TEMPLATE_CONTENT = r"""<!DOCTYPE html>
<html lang="sk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
    <title>Apex Bot · RSI + HMA Strategy</title>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-void: #060608;
            --bg-card: #0c0c0f;
            --bg-card-top: #121216;
            --bg-card-bot: #09090c;
            --border-orange: rgba(255, 138, 28, 0.34);
            --border-orange-bright: rgba(255, 152, 42, 0.72);
            --border-dim: rgba(255, 255, 255, 0.08);
            --card-shadow:
                0 10px 30px rgba(0, 0, 0, 0.75),
                0 0 24px rgba(255, 122, 0, 0.14),
                inset 0 1px 0 rgba(255, 175, 85, 0.18);

            --text-white: #f8fafc;
            --text-soft: #cbd5e1;
            --text-muted: #7c8594;

            --orange: #ff7b00;
            --orange-bright: #ff9824;

            --green: #16c75a;
            --green-bright: #24ea6f;
            --green-border: rgba(36, 234, 111, 0.55);

            --red: #ef4444;
            --font-sans: "Inter", -apple-system, BlinkMacSystemFont, sans-serif;
            --font-mono: "JetBrains Mono", monospace;
        }

        * { box-sizing: border-box; margin: 0; padding: 0; }

        html, body {
            width: 100%;
            min-height: 100vh;
            overflow-x: hidden;
            background-color: var(--bg-void);
            background-image:
                radial-gradient(ellipse 75% 40% at 50% -8%, rgba(255, 123, 0, 0.18) 0%, transparent 62%),
                radial-gradient(ellipse 65% 35% at 50% 106%, rgba(255, 123, 0, 0.13) 0%, transparent 58%);
            color: var(--text-white);
            font-family: var(--font-sans);
            -webkit-font-smoothing: antialiased;
            font-variant-numeric: tabular-nums;
        }

        body {
            padding: 16px 24px 24px;
            display: flex;
            flex-direction: column;
        }

        .container {
            width: 100%;
            max-width: 1560px;
            margin: 0 auto;
            display: flex;
            flex-direction: column;
            gap: 14px;
            flex: 1;
        }

        /* ================= TOP BAR ================= */
        .topbar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 14px;
            padding: 4px 2px 6px;
        }

        .brand-area {
            display: flex;
            align-items: center;
            gap: 13px;
        }

        .brand-logo {
            width: 46px;
            height: 46px;
            border-radius: 11px;
            background: linear-gradient(155deg, rgba(255, 136, 0, 0.22), rgba(255, 107, 0, 0.04));
            border: 1px solid rgba(255, 145, 36, 0.45);
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 0 20px rgba(255, 123, 0, 0.18);
            color: var(--orange-bright);
            flex-shrink: 0;
        }

        .brand-text h1 {
            font-size: 1.55rem;
            font-weight: 800;
            letter-spacing: -0.025em;
            line-height: 1.1;
            color: var(--text-white);
        }

        .brand-text p {
            font-size: 0.8rem;
            color: var(--text-soft);
            font-weight: 500;
            margin-top: 2px;
        }

        .topbar-status-group {
            display: flex;
            align-items: center;
            gap: 16px;
            flex-wrap: wrap;
        }

        .bot-status-pill {
            display: inline-flex;
            align-items: center;
            gap: 10px;
            padding: 8px 18px;
            border-radius: 999px;
            background: linear-gradient(180deg, rgba(22, 199, 90, 0.18) 0%, rgba(12, 85, 40, 0.22) 100%);
            border: 1px solid var(--green-border);
            color: var(--text-white);
            font-size: 0.86rem;
            font-weight: 700;
            box-shadow: 0 0 22px rgba(36, 234, 111, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.14);
        }

        .bot-status-pill.paused {
            background: linear-gradient(180deg, rgba(239, 68, 68, 0.18) 0%, rgba(110, 20, 20, 0.22) 100%);
            border-color: rgba(239, 68, 68, 0.55);
            box-shadow: 0 0 22px rgba(239, 68, 68, 0.2);
        }

        .status-led {
            width: 12px;
            height: 12px;
            border-radius: 50%;
            background: var(--green-bright);
            box-shadow: 0 0 12px var(--green-bright);
        }

        .bot-status-pill.paused .status-led {
            background: var(--red);
            box-shadow: 0 0 12px var(--red);
        }

        .top-meta-item {
            display: inline-flex;
            align-items: center;
            gap: 8px;
            font-size: 0.84rem;
            color: var(--text-soft);
            padding-left: 16px;
            border-left: 1px solid rgba(255, 255, 255, 0.12);
        }

        .top-meta-item b {
            color: var(--text-white);
            font-family: var(--font-mono);
            font-size: 0.84rem;
        }

        .topbar-right {
            display: flex;
            align-items: center;
            gap: 12px;
        }

        .mode-chip {
            display: inline-flex;
            align-items: center;
            gap: 9px;
            padding: 9px 15px;
            border-radius: 11px;
            background: linear-gradient(180deg, #16161c 0%, #0d0d11 100%);
            border: 1px solid rgba(255, 255, 255, 0.12);
            color: var(--text-white);
            font-size: 0.83rem;
            font-weight: 600;
            cursor: pointer;
            transition: border-color 0.15s, box-shadow 0.15s;
        }

        .mode-chip:hover {
            border-color: var(--border-orange-bright);
            box-shadow: 0 0 14px rgba(255, 123, 0, 0.2);
        }

        .btn-stop-main {
            display: inline-flex;
            align-items: center;
            gap: 9px;
            padding: 10px 22px;
            border-radius: 12px;
            border: 1px solid rgba(255, 195, 120, 0.55);
            background: linear-gradient(180deg, #ffa02e 0%, #ff6b00 100%);
            color: #ffffff;
            font-size: 0.9rem;
            font-weight: 800;
            letter-spacing: 0.04em;
            cursor: pointer;
            box-shadow: 0 0 28px rgba(255, 115, 0, 0.52), inset 0 1px 0 rgba(255, 255, 255, 0.35);
            transition: transform 0.12s, filter 0.15s;
        }

        .btn-stop-main:hover {
            filter: brightness(1.07);
            transform: translateY(-1px);
        }

        .btn-stop-main.is-paused {
            border-color: rgba(140, 255, 180, 0.55);
            background: linear-gradient(180deg, #28ec72 0%, #13a94b 100%);
            color: #03180b;
            box-shadow: 0 0 28px rgba(36, 234, 111, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.35);
        }

        /* ================= 4 KPI CARDS ================= */
        .kpi-row {
            display: grid;
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 15px;
        }

        .kpi-card {
            background: linear-gradient(180deg, var(--bg-card-top) 0%, var(--bg-card-bot) 100%);
            border: 1px solid var(--border-orange);
            border-radius: 15px;
            padding: 16px 20px;
            display: flex;
            align-items: center;
            gap: 16px;
            box-shadow: var(--card-shadow);
            position: relative;
            overflow: hidden;
        }

        .kpi-card::before {
            content: "";
            position: absolute;
            top: 0;
            left: 18px;
            right: 18px;
            height: 1.5px;
            background: linear-gradient(90deg, transparent, rgba(255, 152, 42, 0.85), transparent);
        }

        .kpi-icon-box {
            width: 48px;
            height: 48px;
            border-radius: 12px;
            background: radial-gradient(circle at 30% 25%, rgba(255, 145, 36, 0.22), rgba(255, 107, 0, 0.05));
            border: 1px solid rgba(255, 145, 36, 0.42);
            display: flex;
            align-items: center;
            justify-content: center;
            color: var(--orange-bright);
            box-shadow: 0 0 16px rgba(255, 123, 0, 0.16);
            flex-shrink: 0;
        }

        .kpi-info {
            display: flex;
            flex-direction: column;
            min-width: 0;
        }

        .kpi-title {
            font-size: 0.8rem;
            color: var(--text-soft);
            font-weight: 500;
        }

        .kpi-main {
            font-family: var(--font-mono);
            font-size: 1.42rem;
            font-weight: 700;
            color: var(--text-white);
            line-height: 1.22;
            margin-top: 2px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .kpi-sub {
            font-family: var(--font-mono);
            font-size: 0.78rem;
            font-weight: 700;
            color: var(--orange-bright);
            margin-top: 3px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .kpi-sub.green { color: var(--green-bright); }
        .kpi-sub.red { color: var(--red); }

        /* ================= NUMBERED CARDS (1-4) ================= */
        .grid-2col {
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 15px;
        }

        .grid-main-bottom {
            display: grid;
            grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr);
            gap: 15px;
            align-items: stretch;
        }

        .apex-card {
            background: linear-gradient(180deg, var(--bg-card-top) 0%, var(--bg-card-bot) 100%);
            border: 1px solid var(--border-orange);
            border-radius: 16px;
            padding: 17px 22px;
            box-shadow: var(--card-shadow);
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            gap: 13px;
            position: relative;
            min-width: 0;
        }

        .apex-card::before {
            content: "";
            position: absolute;
            top: 0;
            left: 24px;
            right: 24px;
            height: 1.5px;
            background: linear-gradient(90deg, transparent, rgba(255, 152, 42, 0.78), transparent);
        }

        .card-head {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            flex-wrap: wrap;
        }

        .card-head-left {
            display: flex;
            align-items: center;
            gap: 12px;
        }

        .step-badge {
            width: 30px;
            height: 30px;
            border-radius: 50%;
            background: linear-gradient(180deg, #ffa02e 0%, #ff6b00 100%);
            color: #09090c;
            font-weight: 800;
            font-size: 0.92rem;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 0 14px rgba(255, 123, 0, 0.55), inset 0 1px 0 rgba(255, 255, 255, 0.4);
            flex-shrink: 0;
        }

        .card-head h2 {
            font-size: 1.08rem;
            font-weight: 700;
            color: var(--text-white);
            letter-spacing: -0.01em;
        }

        /* ================= ON / OFF PILL TOGGLE ================= */
        .pill-toggle {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            min-width: 50px;
            height: 26px;
            padding: 0 12px;
            border-radius: 999px;
            font-family: var(--font-mono);
            font-size: 0.74rem;
            font-weight: 800;
            letter-spacing: 0.04em;
            border: 1px solid rgba(255, 255, 255, 0.14);
            background: #23232c;
            color: var(--text-muted);
            cursor: pointer;
            transition: all 0.15s ease;
            user-select: none;
            flex-shrink: 0;
        }

        .pill-toggle.on {
            background: linear-gradient(180deg, #32f07a 0%, #17b954 100%);
            border-color: rgba(85, 255, 145, 0.72);
            color: #03170a;
            box-shadow: 0 0 15px rgba(36, 234, 111, 0.38), inset 0 1px 0 rgba(255, 255, 255, 0.35);
        }

        /* ================= CARD 1: RSI STRATEGY ================= */
        .rsi-split {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 20px;
            align-items: center;
        }

        .rsi-col-left {
            display: flex;
            flex-direction: column;
            gap: 10px;
            padding-right: 18px;
            border-right: 1px solid rgba(255, 255, 255, 0.1);
        }

        .rsi-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            font-size: 0.9rem;
            font-weight: 600;
            color: var(--text-white);
        }

        .rsi-row-label {
            display: inline-flex;
            align-items: center;
            gap: 5px;
        }

        .inline-val-input {
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid rgba(255, 255, 255, 0.14);
            color: var(--text-soft);
            font-family: var(--font-mono);
            font-size: 0.82rem;
            font-weight: 700;
            width: 50px;
            padding: 2px 4px;
            border-radius: 6px;
            text-align: center;
            transition: border-color 0.15s, color 0.15s;
        }

        .inline-val-input:focus {
            outline: none;
            border-color: var(--orange);
            color: var(--text-white);
            background: #1a1a24;
        }

        .rsi-col-right {
            display: flex;
            flex-direction: column;
            gap: 9px;
        }

        .hma-header-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            font-size: 0.96rem;
            font-weight: 700;
        }

        .hma-subtext {
            font-size: 0.82rem;
            color: var(--text-soft);
        }

        /* ================= CARD 2: POSITION PROTECTION ================= */
        .prot-list {
            display: flex;
            flex-direction: column;
            gap: 7px;
        }

        .prot-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            padding: 8px 12px;
            border-radius: 11px;
            border: 1px solid transparent;
            transition: all 0.15s;
        }

        .prot-row.highlighted {
            border-color: rgba(255, 148, 38, 0.78);
            background: linear-gradient(90deg, rgba(255, 123, 0, 0.11) 0%, rgba(255, 123, 0, 0.04) 100%);
            box-shadow: 0 0 18px rgba(255, 123, 0, 0.18), inset 0 0 12px rgba(255, 123, 0, 0.08);
        }

        .prot-left {
            display: flex;
            align-items: center;
            gap: 11px;
            font-size: 0.9rem;
            font-weight: 600;
            color: var(--text-white);
        }

        .prot-icon {
            color: var(--orange-bright);
            display: inline-flex;
            align-items: center;
            justify-content: center;
            width: 20px;
        }

        .prot-right {
            display: flex;
            align-items: center;
            gap: 14px;
        }

        .pct-input-wrap {
            display: inline-flex;
            align-items: center;
            gap: 3px;
            font-family: var(--font-mono);
            font-size: 0.9rem;
            font-weight: 700;
            color: var(--text-white);
        }

        .pct-input {
            background: transparent;
            border: 1px solid transparent;
            border-bottom: 1px dashed rgba(255, 255, 255, 0.22);
            color: var(--text-white);
            font-family: var(--font-mono);
            font-size: 0.9rem;
            font-weight: 700;
            width: 58px;
            text-align: right;
            padding: 2px 4px;
            border-radius: 5px;
        }

        .pct-input:hover, .pct-input:focus {
            outline: none;
            background: rgba(255, 255, 255, 0.06);
            border-color: var(--orange);
        }

        .card-foot-note {
            display: flex;
            align-items: center;
            gap: 9px;
            font-size: 0.78rem;
            color: var(--text-soft);
            padding-top: 8px;
            border-top: 1px solid rgba(255, 255, 255, 0.08);
        }

        .info-i {
            width: 18px;
            height: 18px;
            border-radius: 50%;
            background: rgba(255, 123, 0, 0.22);
            border: 1px solid var(--orange-bright);
            color: var(--orange-bright);
            font-size: 0.7rem;
            font-weight: 800;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            flex-shrink: 0;
        }

        /* ================= CARD 3: TOP 20 SCANNER TABLE ================= */
        .scanner-meta {
            display: flex;
            align-items: center;
            gap: 12px;
            font-size: 0.8rem;
            color: var(--text-soft);
        }

        .badge-top20 {
            padding: 4px 11px;
            border-radius: 8px;
            border: 1px solid var(--border-orange-bright);
            background: rgba(255, 123, 0, 0.16);
            color: var(--orange-bright);
            font-weight: 700;
            font-size: 0.76rem;
        }

        .table-wrap {
            width: 100%;
            overflow-x: auto;
        }

        .apex-table {
            width: 100%;
            border-collapse: collapse;
            font-size: 0.85rem;
        }

        .apex-table th {
            text-align: left;
            font-size: 0.76rem;
            font-weight: 600;
            color: var(--text-muted);
            padding: 8px 10px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.1);
            white-space: nowrap;
        }

        .apex-table td {
            padding: 10px 10px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.055);
            color: var(--text-white);
            vertical-align: middle;
            white-space: nowrap;
        }

        .apex-table tr:last-child td {
            border-bottom: none;
        }

        .apex-table tr:hover td {
            background: rgba(255, 255, 255, 0.025);
        }

        .token-cell {
            display: inline-flex;
            align-items: center;
            gap: 9px;
            font-weight: 700;
        }

        .token-avatar {
            width: 24px;
            height: 24px;
            border-radius: 50%;
            background: rgba(255, 123, 0, 0.18);
            border: 1px solid rgba(255, 145, 36, 0.45);
            color: var(--orange-bright);
            font-family: var(--font-mono);
            font-size: 0.66rem;
            font-weight: 800;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            flex-shrink: 0;
        }

        .mono-val {
            font-family: var(--font-mono);
            font-size: 0.84rem;
        }

        .hma-dot {
            display: inline-block;
            width: 8px;
            height: 8px;
            border-radius: 50%;
            margin-right: 7px;
        }

        .hma-dot.green { background: var(--green-bright); box-shadow: 0 0 8px var(--green-bright); }
        .hma-dot.orange { background: var(--orange-bright); box-shadow: 0 0 8px var(--orange-bright); }
        .hma-dot.red { background: var(--red); box-shadow: 0 0 8px var(--red); }

        .pos-pill {
            display: inline-block;
            padding: 2px 10px;
            border-radius: 999px;
            border: 1px solid rgba(56, 189, 248, 0.55);
            background: rgba(56, 189, 248, 0.14);
            color: #7dd3fc;
            font-family: var(--font-mono);
            font-size: 0.72rem;
            font-weight: 700;
        }

        .stav-badge {
            display: inline-block;
            padding: 4px 12px;
            border-radius: 999px;
            font-size: 0.73rem;
            font-weight: 700;
            white-space: nowrap;
        }

        .stav-green {
            background: rgba(22, 199, 90, 0.16);
            border: 1px solid rgba(36, 234, 111, 0.55);
            color: var(--green-bright);
        }

        .stav-orange {
            background: linear-gradient(180deg, #ff9924 0%, #e56200 100%);
            color: #ffffff;
            box-shadow: 0 0 12px rgba(255, 123, 0, 0.35);
        }

        .stav-outline {
            background: rgba(255, 123, 0, 0.11);
            border: 1px solid rgba(255, 145, 36, 0.58);
            color: #ffd4a8;
        }

        .stav-red {
            background: rgba(239, 68, 68, 0.18);
            border: 1px solid rgba(239, 68, 68, 0.55);
            color: #fca5a5;
        }

        .link-orange {
            display: inline-flex;
            align-items: center;
            gap: 8px;
            color: var(--orange-bright);
            font-size: 0.82rem;
            font-weight: 600;
            background: none;
            border: none;
            cursor: pointer;
            padding: 2px 0;
        }

        .link-orange:hover {
            text-decoration: underline;
        }

        /* ================= CARD 4: BOT STATUS & EVENTS ================= */
        .right-stack {
            display: flex;
            flex-direction: column;
            gap: 15px;
            min-width: 0;
        }

        .status-rows {
            display: flex;
            flex-direction: column;
            gap: 11px;
        }

        .s-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            font-size: 0.86rem;
        }

        .s-row-left {
            display: flex;
            align-items: center;
            gap: 10px;
            color: var(--text-soft);
            flex-shrink: 0;
        }

        .s-row-right {
            font-weight: 700;
            color: var(--text-white);
            font-family: var(--font-mono);
            font-size: 0.82rem;
            text-align: right;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .state-pill-outline {
            padding: 5px 13px;
            border-radius: 9px;
            border: 1px solid var(--green-border);
            background: rgba(22, 199, 90, 0.12);
            color: var(--green-bright);
            font-size: 0.8rem;
            font-weight: 700;
            box-shadow: 0 0 14px rgba(36, 234, 111, 0.16);
        }

        .events-list {
            display: flex;
            flex-direction: column;
            gap: 8px;
            font-size: 0.8rem;
        }

        .event-item {
            display: flex;
            align-items: center;
            gap: 10px;
            color: var(--text-soft);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .ev-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            flex-shrink: 0;
        }

        .ev-time {
            font-family: var(--font-mono);
            color: var(--text-muted);
            font-size: 0.78rem;
            flex-shrink: 0;
        }

        /* ================= BOTTOM BAR ================= */
        .bottom-bar {
            background: linear-gradient(180deg, var(--bg-card-top) 0%, var(--bg-card-bot) 100%);
            border: 1px solid var(--border-orange);
            border-radius: 16px;
            padding: 13px 20px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 16px;
            box-shadow: var(--card-shadow);
            position: relative;
        }

        .bottom-bar::before {
            content: "";
            position: absolute;
            top: 0;
            left: 24px;
            right: 24px;
            height: 1.5px;
            background: linear-gradient(90deg, transparent, rgba(255, 152, 42, 0.72), transparent);
        }

        .health-box {
            display: flex;
            align-items: center;
            gap: 13px;
            min-width: 0;
            flex: 1 1 260px;
        }

        .health-check {
            width: 40px;
            height: 40px;
            border-radius: 50%;
            background: linear-gradient(180deg, #32f07a 0%, #14a84b 100%);
            color: #03170a;
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 0 20px rgba(36, 234, 111, 0.45);
            flex-shrink: 0;
        }

        .health-text {
            min-width: 0;
        }

        .health-text strong {
            display: block;
            font-size: 0.9rem;
            color: var(--green-bright);
        }

        .health-text span {
            display: block;
            font-size: 0.78rem;
            color: var(--text-soft);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .bottom-metric {
            display: flex;
            align-items: center;
            gap: 11px;
            padding-left: 18px;
            border-left: 1px solid rgba(255, 255, 255, 0.1);
        }

        .bottom-metric-icon {
            color: var(--orange-bright);
            display: flex;
            align-items: center;
        }

        .bottom-metric small {
            display: block;
            font-size: 0.74rem;
            color: var(--text-muted);
        }

        .bottom-metric b {
            font-family: var(--font-mono);
            font-size: 0.95rem;
            color: var(--text-white);
        }

        .btn-settings-drawer {
            display: inline-flex;
            align-items: center;
            gap: 10px;
            padding: 11px 20px;
            border-radius: 12px;
            border: 1px solid var(--border-orange-bright);
            background: linear-gradient(180deg, rgba(255, 145, 36, 0.24) 0%, rgba(255, 107, 0, 0.1) 100%);
            color: var(--text-white);
            font-size: 0.88rem;
            font-weight: 700;
            cursor: pointer;
            box-shadow: 0 0 20px rgba(255, 123, 0, 0.24);
            transition: all 0.15s;
        }

        .btn-settings-drawer:hover {
            background: linear-gradient(180deg, rgba(255, 145, 36, 0.36) 0%, rgba(255, 107, 0, 0.18) 100%);
            border-color: #ffb057;
        }

        /* ================= EXPANDABLE SETTINGS & MANAGEMENT PANEL ================= */
        .drawer-overlay {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(3, 3, 6, 0.84);
            backdrop-filter: blur(6px);
            z-index: 900;
            overflow-y: auto;
            padding: 24px 16px 48px;
        }

        .drawer-overlay.open {
            display: block;
        }

        .drawer-box {
            max-width: 1180px;
            margin: 0 auto;
            background: #0f0f14;
            border: 1px solid var(--border-orange-bright);
            border-radius: 16px;
            padding: 22px;
            box-shadow: 0 24px 60px rgba(0, 0, 0, 0.88), var(--card-shadow);
            display: flex;
            flex-direction: column;
            gap: 18px;
        }

        .drawer-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 12px;
            padding-bottom: 14px;
            border-bottom: 1px solid var(--border-dim);
        }

        .drawer-header h3 {
            font-size: 1.15rem;
            font-weight: 800;
            color: var(--orange-bright);
            display: flex;
            align-items: center;
            gap: 10px;
        }

        .drawer-actions {
            display: flex;
            align-items: center;
            gap: 8px;
            flex-wrap: wrap;
        }

        .btn-ui {
            padding: 7px 13px;
            border-radius: 8px;
            border: 1px solid var(--border-dim);
            background: #181822;
            color: var(--text-white);
            font-size: 0.78rem;
            font-weight: 700;
            cursor: pointer;
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            transition: all 0.14s;
        }

        .btn-ui:hover {
            border-color: var(--border-orange-bright);
            background: #20202d;
        }

        .btn-ui.orange {
            background: var(--orange);
            border-color: var(--orange);
            color: #0b0b0e;
        }

        .btn-ui.green {
            background: var(--green-bright);
            border-color: var(--green-bright);
            color: #04170b;
        }

        .btn-ui.red {
            background: var(--red);
            border-color: var(--red);
            color: #ffffff;
        }

        .drawer-tabs {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
        }

        .d-tab {
            padding: 7px 14px;
            border-radius: 8px;
            border: 1px solid var(--border-dim);
            background: #15151d;
            color: var(--text-soft);
            font-size: 0.8rem;
            font-weight: 700;
            cursor: pointer;
        }

        .d-tab.active {
            background: var(--orange);
            border-color: var(--orange);
            color: #0b0b0e;
        }

        .d-pane {
            display: none;
            flex-direction: column;
            gap: 14px;
        }

        .d-pane.active {
            display: flex;
        }

        .cfg-grid {
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 14px;
        }

        .cfg-section {
            background: #14141b;
            border: 1px solid var(--border-dim);
            border-radius: 12px;
            padding: 14px 16px;
            display: flex;
            flex-direction: column;
            gap: 10px;
        }

        .cfg-section h4 {
            font-size: 0.84rem;
            color: var(--orange-bright);
            text-transform: uppercase;
            letter-spacing: 0.04em;
            padding-bottom: 6px;
            border-bottom: 1px solid var(--border-dim);
        }

        .chip-group {
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
        }

        .chip-btn {
            padding: 5px 10px;
            border-radius: 7px;
            border: 1px solid var(--border-dim);
            background: #1b1b24;
            color: var(--text-soft);
            font-family: var(--font-mono);
            font-size: 0.76rem;
            font-weight: 700;
            cursor: pointer;
        }

        .chip-btn.active {
            background: var(--orange);
            border-color: var(--orange);
            color: #0b0b0e;
        }

        .cfg-fields {
            display: flex;
            flex-wrap: wrap;
            gap: 8px 10px;
        }

        .cfg-field {
            display: inline-flex;
            align-items: center;
            gap: 7px;
            padding: 5px 10px;
            border-radius: 8px;
            background: #1a1a23;
            border: 1px solid var(--border-dim);
            font-size: 0.8rem;
            color: var(--text-soft);
        }

        .cfg-field b {
            color: var(--text-white);
        }

        .cfg-input, .cfg-select {
            background: #0d0d12;
            border: 1px solid rgba(255, 255, 255, 0.14);
            color: var(--text-white);
            font-family: var(--font-mono);
            font-size: 0.78rem;
            font-weight: 700;
            padding: 4px 7px;
            border-radius: 6px;
        }

        .cfg-input { width: 68px; text-align: right; }

        .cfg-notes {
            width: 100%;
            min-height: 76px;
            background: #0d0d12;
            border: 1px solid rgba(255, 255, 255, 0.14);
            color: var(--text-white);
            font-family: var(--font-mono);
            font-size: 0.78rem;
            padding: 10px;
            border-radius: 8px;
            resize: vertical;
        }

        .toast-wrap {
            position: fixed;
            right: 20px;
            bottom: 20px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            z-index: 1200;
        }

        .toast-msg {
            background: #16161f;
            border: 1px solid var(--orange);
            color: var(--text-white);
            font-size: 0.8rem;
            font-weight: 600;
            padding: 10px 15px;
            border-radius: 10px;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.7);
        }

        @media (max-width: 1080px) {
            body { padding: 12px; }
            .kpi-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
            .grid-2col, .grid-main-bottom, .cfg-grid { grid-template-columns: 1fr; }
        }
        @media (max-width: 640px) {
            .kpi-row { grid-template-columns: 1fr; }
            .rsi-split { grid-template-columns: 1fr; }
            .rsi-col-left { border-right: none; padding-right: 0; border-bottom: 1px solid var(--border-dim); padding-bottom: 10px; }
            .bottom-metric { border-left: none; padding-left: 0; }
        }

        .apex-chart-card { margin: 18px 0 22px; padding: 16px; background: linear-gradient(180deg,#101014,#09090c); border: 1px solid var(--border-orange); border-radius: 16px; box-shadow: var(--card-shadow); }
        .apex-chart-head { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:12px; }
        .apex-chart-title { color:var(--text-white); font-weight:800; letter-spacing:.03em; }
        .apex-chart-meta { color:var(--text-muted); font: 11px var(--font-mono); margin-top:4px; }
        .apex-chart-tools { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
        .apex-chart-tools select,.apex-chart-tools button { background:#151519; color:#f8fafc; border:1px solid rgba(255,138,28,.45); border-radius:8px; padding:8px 10px; font:12px var(--font-mono); }
        #apex-price-chart { width:100%; height:390px; position:relative; }
        #apex-hma-pulse-dot { position:absolute; width:9px; height:9px; border-radius:50%; pointer-events:none; z-index:5; transform:translate(-50%,-50%); animation:hmaPulse 1.8s ease-in-out infinite; display:none; }
        #apex-open-summaries { display:flex; gap:8px; flex-wrap:wrap; margin:0 0 10px; }
        .apex-open-summary { cursor:pointer; border:1px solid rgba(255,138,28,.32); border-radius:8px; padding:7px 10px; background:#0b0b0e; color:#f8fafc; font:11px var(--font-mono); }
        .apex-open-summary.active { border-color:#ff9824; box-shadow:0 0 10px rgba(255,123,0,.15); }
        .apex-measure-value { color:#ffb15c; font:11px var(--font-mono); }
        #apex-rsi-chart { width:100%; height:125px; margin-top:6px; }
        .apex-chart-foot { display:flex; gap:16px; flex-wrap:wrap; color:var(--text-muted); font:11px var(--font-mono); margin-top:8px; }
        .apex-chart-foot b { color:#f8fafc; font-weight:600; }
        .hma-pulse { display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:6px; animation:hmaPulse 1.8s ease-in-out infinite; }
        .hma-pulse.green { background:#19d66b; box-shadow:0 0 5px #19d66b; }
        .hma-pulse.red { background:#ef4444; box-shadow:0 0 5px #ef4444; }
        @keyframes hmaPulse { 0%,100% { opacity:.45; transform:scale(.85); } 50% { opacity:1; transform:scale(1.25); } }
        @media(max-width:700px) { #apex-price-chart{height:310px;} #apex-rsi-chart{height:110px;} .apex-chart-card{padding:10px;} }
    </style>
</head>
<body>
    <div class="container">
        <!-- TOP HEADER BAR -->
        <header class="topbar">
            <div class="brand-area">
                <div class="brand-logo">
                    <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M3 16l5-5 4 4 8-8"/><path d="M16 7h4v4"/>
                        <rect x="4" y="15" width="3" height="5" rx="0.5" fill="currentColor" opacity="0.55"/>
                        <rect x="10" y="12" width="3" height="8" rx="0.5" fill="currentColor" opacity="0.75"/>
                        <rect x="16" y="9" width="3" height="11" rx="0.5" fill="currentColor"/>
                    </svg>
                </div>
                <div class="brand-text">
                    <h1>Apex Bot</h1>
                    <p id="brand-subtitle">RSI + HMA Strategy</p>
                </div>
            </div>

            <div class="topbar-status-group">
                <div id="top-bot-pill" class="bot-status-pill {% if not IS_BOT_ACTIVE %}paused{% endif %}">
                    <span class="status-led"></span>
                    <span id="top-bot-label">{% if IS_BOT_ACTIVE %}Bot je AKTÍVNY{% else %}Bot je POZASTAVENÝ{% endif %}</span>
                </div>

                <div class="top-meta-item">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
                    <span>Čas: <b id="top-clock">--:--:--</b> (SK)</span>
                </div>

                <div class="top-meta-item" style="cursor:pointer;" onclick="openSettingsDrawer('general')" title="Klikni pre zmenu Timeframe">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#ff9824" stroke-width="2.2"><rect x="3" y="12" width="4" height="8" rx="1"/><rect x="10" y="8" width="4" height="12" rx="1"/><rect x="17" y="4" width="4" height="16" rx="1"/></svg>
                    <span>Timeframe: <b id="top-tf-val">{{ CURRENT_TIMEFRAME|lower }}</b></span>
                </div>
            </div>

            <div class="topbar-right">
                <button class="mode-chip" onclick="openSettingsDrawer('general')" title="Otvoriť nastavenia účtu a stratégie">
                    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#ff9824" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>
                    <span>OKX Demo</span>
                    <span style="opacity:0.7;">⌄</span>
                </button>

                <button id="main-toggle-btn" class="btn-stop-main {% if not IS_BOT_ACTIVE %}is-paused{% endif %}" onclick="toggleBot()">
                    <span id="main-toggle-icon">■</span>
                    <span id="main-toggle-text">{% if IS_BOT_ACTIVE %}STOP{% else %}ŠTART{% endif %}</span>
                </button>
            </div>
        </header>

        <section class="apex-chart-card" id="apex-chart-card">
            <div class="apex-chart-head">
                <div>
                    <div class="apex-chart-title">APEX LIVE CHART <span style="color:var(--orange-bright);font-size:11px;">· OKX LIVE</span></div>
                    <div class="apex-chart-meta" id="apex-chart-meta">Čakám na trhové dáta…</div>
                </div>
                <div class="apex-chart-tools">
                    <select id="apex-chart-symbol" aria-label="Vyber token pre graf"></select>
                    <button type="button" onclick="apexChartFit()">FIT</button>
                    <button type="button" onclick="apexToggleMeasure()" id="apex-measure-btn">MERANIE</button>
                    <button type="button" onclick="apexChartFullscreen()">FULLSCREEN</button>
                </div>
            </div>
            <div id="apex-open-summaries"></div>
            <div id="apex-price-chart"><div id="apex-hma-pulse-dot"></div></div>
            <div class="apex-measure-value" id="apex-measure-value">Meranie: klikni na tlačidlo MERANIE a potom na dva body grafu.</div>
            <div id="apex-rsi-chart"></div>
            <div class="apex-chart-foot">
                <span><b>SVIEČKY:</b> <span id="apex-chart-candle-mode">—</span></span>
                <span><b>HMA:</b> <span id="apex-chart-hma-label">—</span></span>
                <span><b>RSI:</b> <span id="apex-chart-rsi-label">—</span></span>
                <span><b>OBCHOD:</b> <span id="apex-chart-trade-label">—</span></span>
            </div>
        </section>

        <!-- 4 KPI SUMMARY CARDS -->
        <section class="kpi-row">
            <div class="kpi-card">
                <div class="kpi-icon-box">
                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.66 3.58 3 8 3s8-1.34 8-3V6"/><path d="M4 12v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6"/></svg>
                </div>
                <div class="kpi-info">
                    <span class="kpi-title">Zostatok</span>
                    <div class="kpi-main" id="kpi-balance">-- USDC</div>
                    <div class="kpi-sub" id="kpi-balance-sub">Win Rate: 0.0% (0 obchodov)</div>
                </div>
            </div>

            <div class="kpi-card">
                <div class="kpi-icon-box">
                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/><polyline points="16 7 22 7 22 13"/></svg>
                </div>
                <div class="kpi-info">
                    <span class="kpi-title">Aktuálny zisk/Strata</span>
                    <div class="kpi-main" id="kpi-pnl">+0.00 USDC</div>
                    <div class="kpi-sub green" id="kpi-pnl-pct">+0.00 %</div>
                </div>
            </div>

            <div class="kpi-card" style="cursor:pointer;" onclick="openSettingsDrawer('positions')" title="Klikni pre správu otvorených pozícií">
                <div class="kpi-icon-box">
                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M7 10l5-5 5 5"/><path d="M17 14l-5 5-5-5"/></svg>
                </div>
                <div class="kpi-info">
                    <span class="kpi-title">Otvorené pozície</span>
                    <div class="kpi-main" id="kpi-positions">0 / {{ SETTINGS.max_parallel }} LONG</div>
                    <div class="kpi-sub" id="kpi-positions-sub">(Žiadna otvorená pozícia)</div>
                </div>
            </div>

            <div class="kpi-card">
                <div class="kpi-icon-box">
                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/></svg>
                </div>
                <div class="kpi-info">
                    <span class="kpi-title">Ochranná cena</span>
                    <div class="kpi-main" id="kpi-stop-price">—</div>
                    <div class="kpi-sub" id="kpi-stop-mode">(SL + BE + TTP)</div>
                </div>
            </div>
        </section>

        <!-- ROW 2: CARD 1 (RSI) + CARD 2 (PROTECTION) -->
        <section class="grid-2col">
            <!-- CARD 1: NAKUPNA STRATEGIA - RSI -->
            <div class="apex-card">
                <div class="card-head">
                    <div class="card-head-left">
                        <span class="step-badge">1</span>
                        <h2>Nákupná stratégia – RSI</h2>
                    </div>
                    <label style="display:flex;align-items:center;gap:8px;color:var(--text-soft);font-size:.82rem;">
                        Aktívna stratégia
                        <select id="q-strategy-mode" class="cfg-select" style="min-width:145px;" onchange="changeStrategyMode(this.value)">
                            <option value="RSI" {% if SETTINGS.strategy_mode == 'RSI' %}selected{% endif %}>RSI STRATÉGIA</option>
                            <option value="HMA" {% if SETTINGS.strategy_mode == 'HMA' %}selected{% endif %}>HMA STRATÉGIA</option>
                        </select>
                    </label>
                </div>

                <div class="rsi-split">
                    <div class="rsi-col-left">
                        <div class="rsi-row">
                            <span class="rsi-row-label">
                                RSI BUY1 (&le;<input type="number" id="q-rsi-buy1" class="inline-val-input" step="0.5" min="5" max="100" value="{{ SETTINGS.rsi_buy1_level|int }}" onchange="quickSaveNumber('rsi_buy1_level', this.value)">)
                            </span>
                            <button type="button" id="q-rsi-buy1-enabled" class="pill-toggle {% if SETTINGS.rsi_buy1_enabled %}on{% endif %}" onclick="quickToggleSetting('rsi_buy1_enabled', this)">
                                {% if SETTINGS.rsi_buy1_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>

                        <div class="rsi-row">
                            <span class="rsi-row-label">
                                RSI BUY2 (&le;<input type="number" id="q-rsi-buy2" class="inline-val-input" step="0.5" min="5" max="100" value="{{ SETTINGS.rsi_buy2_level|int }}" onchange="quickSaveNumber('rsi_buy2_level', this.value)">)
                            </span>
                            <button type="button" id="q-rsi-buy2-enabled" class="pill-toggle {% if SETTINGS.rsi_buy2_enabled %}on{% endif %}" onclick="quickToggleSetting('rsi_buy2_enabled', this)">
                                {% if SETTINGS.rsi_buy2_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>

                        <div class="rsi-row">
                            <span class="rsi-row-label">
                                RSI BUY3 (&le;<input type="number" id="q-rsi-buy3" class="inline-val-input" step="0.5" min="5" max="100" value="{{ SETTINGS.rsi_buy3_level|int }}" onchange="quickSaveNumber('rsi_buy3_level', this.value)">)
                            </span>
                            <button type="button" id="q-rsi-buy3-enabled" class="pill-toggle {% if SETTINGS.rsi_buy3_enabled %}on{% endif %}" onclick="quickToggleSetting('rsi_buy3_enabled', this)">
                                {% if SETTINGS.rsi_buy3_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>
                    </div>

                    <div class="rsi-col-right">
                        <div class="hma-header-row">
                            <span>HMA poistka</span>
                            <button type="button" id="q-hma-filter" class="pill-toggle {% if SETTINGS.hma_rsi_filter_enabled %}on{% endif %}" onclick="quickToggleSetting('hma_rsi_filter_enabled', this)">
                                {% if SETTINGS.hma_rsi_filter_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>
                        <p class="hma-subtext">Nákup iba pri zelenej HMA ({{ SETTINGS.trend_ma_len }})</p>
                        <div class="hma-header-row" style="margin-top:8px;">
                            <span>HMA RED EXIT – predaj pri červenej</span>
                            <button type="button" id="q-hma-red-exit" class="pill-toggle {% if SETTINGS.hma_rsi_red_exit_enabled %}on{% endif %}" onclick="quickToggleSetting('hma_rsi_red_exit_enabled', this)">{% if SETTINGS.hma_rsi_red_exit_enabled %}ON{% else %}OFF{% endif %}</button>
                        </div>
                    </div>
                </div>

                <div class="card-foot-note">
                    <span class="info-i">i</span>
                    <span>RSI rozhoduje, kedy kúpiť. HMA potvrdzuje trend.</span>
                </div>
            </div>

            <!-- CARD 2: OCHRANA POZICIE -->
            <div class="apex-card">
                <div class="card-head">
                    <div class="card-head-left">
                        <span class="step-badge">2</span>
                        <h2>Ochrana pozície</h2>
                    </div>
                </div>

                <div class="prot-list">
                    <div class="prot-row">
                        <div class="prot-left">
                            <span class="prot-icon">
                                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
                            </span>
                            <span>Stop Loss (SL)</span>
                        </div>
                        <div class="prot-right">
                            <div class="pct-input-wrap">
                                <input type="number" id="q-sl-pct" class="pct-input" step="0.05" min="0.05" max="50" value="{{ '%.2f'|format(SETTINGS.sl_pct) }}" onchange="quickSaveNumber('sl_pct', this.value)">
                                <span>%</span>
                            </div>
                            <button type="button" id="q-sl-enabled" class="pill-toggle {% if SETTINGS.sl_enabled %}on{% endif %}" onclick="quickToggleSetting('sl_enabled', this)">
                                {% if SETTINGS.sl_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>
                    </div>

                    <div class="prot-row {% if SETTINGS.be_enabled %}highlighted{% endif %}" id="be-highlight-row">
                        <div class="prot-left">
                            <span class="prot-icon">
                                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 3v18"/><path d="M3 7h18"/><path d="M6 7l-3 6h6l-3-6z"/><path d="M18 7l-3 6h6l-3-6z"/></svg>
                            </span>
                            <span>Break Even (BE)</span>
                        </div>
                        <div class="prot-right">
                            <div class="pct-input-wrap">
                                <span>+</span>
                                <input type="number" id="q-be-pct" class="pct-input" step="0.05" min="0.05" max="10" value="{{ '%.2f'|format(SETTINGS.be_activation_pct) }}" onchange="quickSaveNumber('be_activation_pct', this.value)">
                                <span>%</span>
                            </div>
                            <button type="button" id="q-be-enabled" class="pill-toggle {% if SETTINGS.be_enabled %}on{% endif %}" onclick="quickToggleSetting('be_enabled', this)">
                                {% if SETTINGS.be_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>
                    </div>

                    <div class="prot-row">
                        <div class="prot-left">
                            <span class="prot-icon">
                                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 2c.5 4.5-3 6.5-3 10a5 5 0 0 0 10 0c0-3.5-3.5-5.5-3-10-1 2-2.5 3-4 0z"/></svg>
                            </span>
                            <span>Trailing Take Profit (TTP)</span>
                        </div>
                        <div class="prot-right">
                            <div class="pct-input-wrap">
                                <input type="number" id="q-ttp-trail" class="pct-input" step="0.05" min="0.05" max="25" value="{{ '%.2f'|format(SETTINGS.ttp_trail_pct) }}" onchange="quickSaveNumber('ttp_trail_pct', this.value)">
                                <span>%</span>
                            </div>
                            <button type="button" id="q-ttp-enabled" class="pill-toggle {% if SETTINGS.ttp_enabled %}on{% endif %}" onclick="quickToggleSetting('ttp_enabled', this)">
                                {% if SETTINGS.ttp_enabled %}ON{% else %}OFF{% endif %}
                            </button>
                        </div>
                    </div>
                </div>

                <div class="card-foot-note">
                    <span class="info-i">i</span>
                    <span id="be-foot-desc">BE sa aktivuje pri zisku +{{ '%.2f'|format(SETTINGS.be_activation_pct) }} % a chráni vstupnú cenu.</span>
                </div>
            </div>
        </section>

        <!-- ROW 3: CARD 3 (SCANNER) + CARD 4 (STATUS + EVENTS) -->
        <section class="grid-main-bottom">
            <!-- CARD 3: SKENOVANIE TOP 20 TOKENOV -->
            <div class="apex-card">
                <div class="card-head">
                    <div class="card-head-left">
                        <span class="step-badge">3</span>
                        <h2>Skenovanie Top 20 likvidnych tokenov</h2>
                    </div>
                    <div class="scanner-meta">
                        <span style="cursor:pointer;" onclick="refreshStatus()" title="Obnoviť dáta">↻ Aktualizované: <b id="scanner-updated-time" style="color:var(--text-white);font-family:var(--font-mono);">--:--:--</b></span>
                        <span class="badge-top20" id="scanner-count-badge">Top 20</span>
                    </div>
                </div>

                <div class="table-wrap">
                    <table class="apex-table">
                        <thead>
                            <tr>
                                <th>#</th>
                                <th>Token</th>
                                <th>Cena (USDC)</th>
                                <th>RSI</th>
                                <th>HMA</th>
                                <th>Pozícia</th>
                                <th>Výsledok</th>
                                <th>Stav</th>
                            </tr>
                        </thead>
                        <tbody id="top-scanner-body">
                            <tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:18px;">Načítavam živé dáta z OKX...</td></tr>
                        </tbody>
                    </table>
                </div>

                <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding-top:4px;">
                    <button type="button" class="link-orange" id="toggle-all-tokens-btn" onclick="toggleShowAllTokens()">
                        <span>☰</span>
                        <span id="toggle-all-tokens-label">Zobraziť všetkých 20 tokenov →</span>
                    </button>
                    <button type="button" class="link-orange" style="color:var(--text-soft);" onclick="openSettingsDrawer('positions')">
                        <span>Otvorené pozície &amp; ručný obchod →</span>
                    </button>
                </div>
            </div>

            <!-- RIGHT COLUMN: CARD 4 (STAV BOTA) + POSLEDNE UDALOSTI -->
            <div class="right-stack">
                <div class="apex-card">
                    <div class="card-head">
                        <div class="card-head-left">
                            <span class="step-badge">4</span>
                            <h2>Stav bota</h2>
                        </div>
                    </div>

                    <div class="status-rows">
                        <div class="s-row">
                            <div class="s-row-left">
                                <span style="color:var(--orange-bright);">▶</span>
                                <span>Posledný signál</span>
                            </div>
                            <div class="s-row-right" id="status-last-signal">—</div>
                        </div>

                        <div class="s-row">
                            <div class="s-row-left">
                                <span style="color:var(--orange-bright);">⚑</span>
                                <span>Posledný obchod</span>
                            </div>
                            <div class="s-row-right" id="status-last-trade">—</div>
                        </div>

                        <div class="s-row">
                            <div class="s-row-left">
                                <span style="color:var(--orange-bright);">〰</span>
                                <span>Aktuálny stav</span>
                            </div>
                            <div class="state-pill-outline" id="status-current-pill">Čaká na ďalší signál</div>
                        </div>

                        <div class="s-row" style="padding-top:9px;border-top:1px solid rgba(255,255,255,0.08);">
                            <div class="s-row-left">
                                <span style="color:#38bdf8;">✈</span>
                                <span>Telegram</span>
                            </div>
                            <div class="s-row-right" style="color:var(--green-bright);display:inline-flex;align-items:center;gap:7px;">
                                <span style="width:9px;height:9px;border-radius:50%;background:var(--green-bright);box-shadow:0 0 8px var(--green-bright);display:inline-block;"></span>
                                <span>Pripojený</span>
                            </div>
                        </div>
                    </div>
                </div>

                <div class="apex-card" style="flex:1;">
                    <div class="card-head">
                        <h2 style="font-size:0.96rem;">Posledné udalosti</h2>
                        <button type="button" class="link-orange" style="font-size:0.78rem;" onclick="openSettingsDrawer('logs')">Zobraziť všetky</button>
                    </div>
                    <div class="events-list" id="recent-events-list">
                        <div class="event-item"><span class="ev-dot" style="background:var(--green-bright);"></span><span>Čakám na prvé udalosti motora...</span></div>
                    </div>
                </div>
            </div>
        </section>

        <!-- PODMIENKY STRATEGIE: live documentation generated from current settings -->
        <section class="apex-card" id="strategy-conditions-panel" style="margin:18px 0;padding:20px;">
            <div class="card-head"><div class="card-head-left"><span class="step-badge">5</span><h2>PODMIENKY STRATÉGIE</h2></div><span style="color:var(--text-muted);font-size:.78rem;">Automaticky podľa aktuálnych nastavení</span></div>
            <div id="strategy-conditions-content" style="color:var(--text-soft);font-size:.88rem;line-height:1.65;">
                <h3>Načítavam pravidlá stratégie…</h3>
            </div>
        </section>

        <!-- BOTTOM BAR -->
        <footer class="bottom-bar">
            <div class="health-box">
                <div class="health-check">
                    <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
                </div>
                <div class="health-text">
                    <strong id="bottom-health-title">{% if IS_BOT_ACTIVE %}Všetko funguje správne{% else %}Bot je pozastavený{% endif %}</strong>
                    <span id="bottom-health-sub">{{ CURRENT_STAGE }}</span>
                </div>
            </div>

            <div class="bottom-metric" style="cursor:pointer;" onclick="openSettingsDrawer('general')" title="Klikni pre zmenu rozpočtu">
                <div class="bottom-metric-icon">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><rect x="3" y="12" width="4" height="8" rx="1"/><rect x="10" y="7" width="4" height="13" rx="1"/><rect x="17" y="3" width="4" height="17" rx="1"/></svg>
                </div>
                <div>
                    <small>Rozpočet na obchod:</small>
                    <b id="bottom-budget">{{ SETTINGS.max_budget_cap|int }} USDC</b>
                </div>
            </div>

            <div class="bottom-metric" style="cursor:pointer;" onclick="openSettingsDrawer('general')" title="Klikni pre zmenu pauzy">
                <div class="bottom-metric-icon">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>
                </div>
                <div>
                    <small>Cooldown po obchode:</small>
                    <b id="bottom-cooldown">{{ (SETTINGS.reentry_cooldown_sec // 60) }} min</b>
                </div>
            </div>

            <div class="bottom-metric" style="cursor:pointer;" onclick="openSettingsDrawer('general')" title="Klikni pre zmenu poplatkov">
                <div class="bottom-metric-icon" style="font-family:var(--font-mono);font-weight:800;font-size:1.15rem;">%</div>
                <div>
                    <small>Poplatky (taker):</small>
                    <b id="bottom-fee">{{ '%.2f'|format(SETTINGS.taker_fee_pct) }} %</b>
                </div>
            </div>

            <button type="button" class="btn-settings-drawer" onclick="openSettingsDrawer('general')">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#ff9824" stroke-width="2.2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
                <span>Nastavenia</span>
                <span style="opacity:0.75;">⌄</span>
            </button>
        </footer>
    </div>

    <!-- ================= TAX RECORDS / TRADE HISTORY ================= -->
    <section class="panel-card" id="tax-records-panel" style="margin:18px 0;padding:18px;border:1px solid var(--border-dim);border-radius:14px;background:var(--panel-bg,#111118);">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div><h2 style="margin:0;color:var(--text-white);font-size:1.15rem;">Daňové záznamy</h2>
            <p style="margin:5px 0 0;color:var(--text-muted);font-size:.82rem;">Samostatná evidencia skutočných OKX fillov a poplatkov. Bez vplyvu na obchodnú stratégiu.</p></div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
                <button class="btn-ui" type="button" onclick="taxRefresh()">OBNOVIŤ</button>
                <button class="btn-ui orange" type="button" onclick="taxBackupNow()">VYTVORIŤ ZÁLOHU TERAZ</button>
                <a class="btn-ui" href="#" onclick="taxDownloadAll();return false;">STIAHNUŤ VŠETKY ZÁZNAMY CSV</a>
                <a class="btn-ui" href="#" onclick="taxDownloadDb();return false;">STIAHNUŤ DB ZÁLOHU</a>
            </div>
        </div>
        <div id="tax-auth-note" style="margin-top:12px;padding:10px;border-radius:8px;background:rgba(255,152,36,.10);color:var(--text-muted);font-size:.82rem;">Pre bezpečný prístup nastav v Render premennú APEX_TAX_ACCESS_TOKEN. Token sa zadáva iba v tomto prehliadači.</div>
        <div id="tax-summary" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:14px 0;">
            <div class="cfg-section"><small>Objednávky</small><b id="tax-orders">—</b></div>
            <div class="cfg-section"><small>Čiastkové fill-y</small><b id="tax-fills">—</b></div>
            <div class="cfg-section"><small>Archivované mesiace</small><b id="tax-months-count">—</b></div>
            <div class="cfg-section"><small>Posledný fill</small><b id="tax-last-fill">—</b></div>
            <div class="cfg-section"><small>Posledná záloha</small><b id="tax-backup-time">—</b></div>
            <div class="cfg-section"><small>Veľkosť zálohy</small><b id="tax-backup-size">—</b></div>
        </div>
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:12px 0;">
            <label for="tax-month-select" style="color:var(--text-muted);font-size:.85rem;">Vybraný mesiac:</label>
            <select id="tax-month-select" class="cfg-input" style="max-width:180px;" onchange="taxLoadFills()"><option value="">Všetky (posledných 500)</option></select>
            <a class="btn-ui" href="#" onclick="taxDownloadMonth();return false;">STIAHNUŤ MESAČNÝ CSV REPORT</a>
        </div>
        <div style="overflow-x:auto;">
            <table style="width:100%;border-collapse:collapse;font-size:.78rem;min-width:760px;">
                <thead><tr style="color:var(--orange);text-align:left;border-bottom:1px solid var(--border-dim);"><th style="padding:8px;">Čas</th><th>Trh</th><th>Strana</th><th>Fill množstvo</th><th>Cena</th><th>Poplatok</th><th>Fee mena</th><th>ordId / tradeId</th></tr></thead>
                <tbody id="tax-fills-body"><tr><td colspan="8" style="padding:12px;color:var(--text-muted);">Zadaj prístupový token a obnov záznamy.</td></tr></tbody>
            </table>
        </div>
        <p style="margin:12px 0 0;color:var(--text-muted);font-size:.75rem;">Hrubé množstvo fillu, poplatok a čisté množstvo sa ukladajú oddelene. CSV je surový export na kontrolu/import; nejde o hotové slovenské daňové priznanie.</p>
    </section>

    <!-- ================= FULL SETTINGS & MANAGEMENT DRAWER ================= -->
    <div id="settings-drawer" class="drawer-overlay" onclick="if(event.target===this) closeSettingsDrawer()">
        <div class="drawer-box">
            <div class="drawer-header">
                <h3>⚙ Kompletné nastavenia a správa bota</h3>
                <div class="drawer-actions">
                    <button type="button" id="drawer-compound-btn" class="btn-ui {% if SETTINGS.compounding_enabled %}orange{% endif %}" onclick="toggleCompounding()">COMPOUND: {% if SETTINGS.compounding_enabled %}ON{% else %}OFF{% endif %}</button>
                    <a class="btn-ui" href="/api/download-logs-24h" download>STIAHNUŤ LOGY 24H</a>
                    <button type="button" class="btn-ui" onclick="resetPageFull()">RESET STRÁNKY</button>
                    <button type="button" id="drawer-sellall-btn" class="btn-ui red" onclick="sellNow()">PREDAŤ VŠETKO (SELL ALL)</button>
                    <button type="button" class="btn-ui green" onclick="saveAllDrawerSettings()">ULOŽIŤ NASTAVENIA</button>
                    <button type="button" class="btn-ui" onclick="closeSettingsDrawer()">✕ ZAVRIEŤ</button>
                </div>
            </div>

            <div class="drawer-tabs">
                <button type="button" class="d-tab active" data-dtab="general" onclick="switchDrawerTab('general')">1. TF, Paralelné obchody &amp; Rozpočet</button>
                <button type="button" class="d-tab" data-dtab="strategy" onclick="switchDrawerTab('strategy')">2. RSI, HMA, Sviečky &amp; Ochrana</button>
                <button type="button" class="d-tab" data-dtab="positions" onclick="switchDrawerTab('positions')">3. Otvorené pozície &amp; Ručný nákup</button>
                <button type="button" class="d-tab" data-dtab="logs" onclick="switchDrawerTab('logs')">4. História obchodov &amp; Všetky logy</button>
            </div>

            <!-- DRAWER TAB 1: TF, PARALLEL, BUDGET, COOLDOWN, FEES -->
            <div id="d-pane-general" class="d-pane active">
                <div class="cfg-grid">
                    <div class="cfg-section">
                        <h4>Časový rámec (Timeframe)</h4>
                        <div class="chip-group">
                            {% for tf_item in ['3M', '5M', '8M', '10M', '15M', '20M', '30M', '45M', '1H', '2H', '4H'] %}
                            <button type="button" class="chip-btn d-tf-btn {% if CURRENT_TIMEFRAME|upper == tf_item %}active{% endif %}" data-tf="{{ tf_item }}" onclick="setTf('{{ tf_item|lower }}')">{{ tf_item }}</button>
                            {% endfor %}
                        </div>
                    </div>

                    <div class="cfg-section">
                        <h4>Počet paralelných obchodov</h4>
                        <div class="chip-group">
                            {% for p_cnt in [1, 2, 3, 4] %}
                            <button type="button" class="chip-btn d-par-btn {% if SETTINGS.max_parallel|int == p_cnt %}active{% endif %}" data-val="{{ p_cnt }}" onclick="setParallel({{ p_cnt }})">{{ p_cnt }}x paralelne</button>
                            {% endfor %}
                        </div>
                    </div>

                    <div class="cfg-section">
                        <h4>Max suma na jeden obchod (Rozpočet USDC)</h4>
                        <div class="chip-group">
                            {% for b_amt in [500, 1000, 2000, 3000, 5000, 10000] %}
                            <button type="button" class="chip-btn d-bud-btn {% if SETTINGS.max_budget_cap|int == b_amt %}active{% endif %}" data-val="{{ b_amt }}" onclick="setBudget({{ b_amt }})">{{ b_amt }} USDC</button>
                            {% endfor %}
                        </div>
                    </div>

                    <div class="cfg-section">
                        <h4>Pauza po obchode &amp; Poplatky</h4>
                        <div class="cfg-fields">
                            <label class="cfg-field">
                                Cooldown (sekundy):
                                <input type="number" id="d-cooldown" class="cfg-input" min="0" max="86400" value="{{ SETTINGS.reentry_cooldown_sec }}">
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-sim-fees" {% if SETTINGS.simulate_fees %}checked{% endif %}>
                                <b>Simulovať poplatky</b>
                            </label>
                            <label class="cfg-field">
                                Poplatok 1 strana (%):
                                <input type="number" id="d-fee-pct" class="cfg-input" step="0.01" min="0" max="2" value="{{ SETTINGS.taker_fee_pct }}">
                            </label>
                        </div>
                    </div>
                </div>
            </div>

            <!-- DRAWER TAB 2: ALL STRATEGY & PROTECTION SETTINGS -->
            <div id="d-pane-strategy" class="d-pane">
                <div class="cfg-grid">
                    <div class="cfg-section">
                        <h4>RSI Parametre &amp; Sviečky</h4>
                        <div class="cfg-fields">
                            <p style="color:var(--text-muted);font-size:.8rem;margin:0;">Aktívny režim RSI alebo HMA vyber v hlavnom poli „Aktívna stratégia“. Režimy sú vzájomne výlučné.</p>
                            <label class="cfg-field">
                                Sviečky:
                                <select id="d-candle-type" class="cfg-select">
                                    <option value="normal" {% if SETTINGS.candle_type != 'heikin_ashi' %}selected{% endif %}>Normálne</option>
                                    <option value="heikin_ashi" {% if SETTINGS.candle_type == 'heikin_ashi' %}selected{% endif %}>Heikin-Ashi (HA)</option>
                                </select>
                            </label>
                            <label class="cfg-field">
                                Dĺžka RSI:
                                <input type="number" id="d-rsi-len" class="cfg-input" min="2" max="100" value="{{ SETTINGS.rsi_len }}">
                            </label>
                            <label class="cfg-field">
                                Horná SELL:
                                <input type="number" id="d-rsi-sell" class="cfg-input" step="0.5" min="10" max="100" value="{{ SETTINGS.rsi_sell_level }}">
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-rsi-conf" {% if SETTINGS.rsi_only_confirmed %}checked{% endif %}>
                                Po uzavretí sviečky
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-rsi-sell-exit" {% if SETTINGS.rsi_sell_exit_enabled %}checked{% endif %}>
                                Predaj na RSI SELL
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-fresh-buy" {% if SETTINGS.require_fresh_buy_after_exit %}checked{% endif %}>
                                Čakať na čistý nový BUY
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-rsi-smooth" {% if SETTINGS.rsi_smooth_enabled %}checked{% endif %}>
                                Vyhladiť RSI
                            </label>
                            <label class="cfg-field">
                                Typ:
                                <select id="d-rsi-smooth-type" class="cfg-select">
                                    <option value="EMA" {% if SETTINGS.rsi_smooth_type == 'EMA' %}selected{% endif %}>EMA</option>
                                    <option value="RMA" {% if SETTINGS.rsi_smooth_type == 'RMA' %}selected{% endif %}>RMA</option>
                                    <option value="SMA" {% if SETTINGS.rsi_smooth_type == 'SMA' %}selected{% endif %}>SMA</option>
                                </select>
                            </label>
                            <label class="cfg-field">
                                Dĺžka vyhladenia:
                                <input type="number" id="d-rsi-smooth-len" class="cfg-input" min="1" max="30" value="{{ SETTINGS.rsi_smooth_len }}">
                            </label>
                        </div>
                    </div>

                    <div class="cfg-section">
                        <h4>HMA Poistka &amp; Trend MA Pro</h4>
                        <div class="cfg-fields">
                            <label class="cfg-field">
                                <input type="checkbox" id="d-hma-filter" {% if SETTINGS.hma_rsi_filter_enabled %}checked{% endif %}>
                                <b>HMA poistka RSI – nákup iba pri zelenej</b>
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-hma-red-exit" {% if SETTINGS.hma_rsi_red_exit_enabled %}checked{% endif %}>
                                <b>HMA RED EXIT RSI – predaj pri červenej</b>
                            </label>
                            <p style="color:var(--text-muted);font-size:.8rem;margin:0;">Samostatnú HMA stratégiu vyberáš v poli Aktívna stratégia. RSI a HMA režim sa nikdy nespúšťajú súčasne.</p>
                            <label class="cfg-field">
                                Typ čiary: <b>HMA</b>
                            </label>
                            <label class="cfg-field">
                                Dĺžka:
                                <input type="number" id="d-tma-len" class="cfg-input" min="2" max="500" value="{{ SETTINGS.trend_ma_len }}">
                            </label>
                            <label class="cfg-field">
                                Zdroj:
                                <select id="d-tma-src" class="cfg-select">
                                    {% for m_s in ['close', 'open', 'high', 'low', 'hl2', 'hlc3', 'ohlc4'] %}
                                    <option value="{{ m_s }}" {% if SETTINGS.trend_ma_src == m_s %}selected{% endif %}>{{ m_s }}</option>
                                    {% endfor %}
                                </select>
                            </label>
                            <label class="cfg-field">
                                Sklon (sviečky):
                                <input type="number" id="d-tma-slope" class="cfg-input" min="1" max="10" value="{{ SETTINGS.trend_ma_slope_bars }}">
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-tma-req-pos" {% if SETTINGS.trend_ma_require_price_pos %}checked{% endif %}>
                                Cena nad/pod čiarou
                            </label>
                            <label class="cfg-field">
                                <input type="checkbox" id="d-tma-neutral" {% if SETTINGS.trend_ma_use_neutral %}checked{% endif %}>
                                Neutrálna zóna
                            </label>
                        </div>
                    </div>

                    <div class="cfg-section">
                        <h4>Pokročilá ochrana (Knot SL &amp; TTP Lock)</h4>
                        <div class="cfg-fields">
                            <label class="cfg-field">
                                <input type="checkbox" id="d-candle-sl" {% if SETTINGS.candle_sl_enabled %}checked{% endif %}>
                                <b>Knot sviečky SL</b>
                            </label>
                            <label class="cfg-field">
                                Sviečky dozadu:
                                <select id="d-candle-sl-lb" class="cfg-select">
                                    <option value="1" {% if SETTINGS.candle_sl_lookback == 1 %}selected{% endif %}>1</option>
                                    <option value="2" {% if SETTINGS.candle_sl_lookback == 2 %}selected{% endif %}>2</option>
                                    <option value="3" {% if SETTINGS.candle_sl_lookback == 3 %}selected{% endif %}>3</option>
                                </select>
                            </label>
                            <label class="cfg-field">
                                TTP Lock aktivácia (%):
                                <input type="number" id="d-ttp-lock" class="cfg-input" step="0.1" min="0.05" max="50" value="{{ SETTINGS.ttp_lock_pct }}">
                            </label>
                        </div>
                    </div>

                    <div class="cfg-section">
                        <h4>Poznámky operátora</h4>
                        <textarea id="d-notes" class="cfg-notes" placeholder="Vlastné poznámky...">{{ SETTINGS.operator_notes }}</textarea>
                    </div>
                </div>
            </div>

            <!-- DRAWER TAB 3: OPEN POSITIONS & MANUAL BUY -->
            <div id="d-pane-positions" class="d-pane">
                <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
                    <div style="display:flex;align-items:center;gap:8px;">
                        <input type="text" id="d-manual-coin" class="cfg-input" style="width:95px;text-align:left;text-transform:uppercase;" placeholder="napr. SOL">
                        <button type="button" class="btn-ui green" onclick="manualBuyFromDrawer()">+ RUČNÝ NÁKUP (LONG)</button>
                    </div>
                    <div style="display:flex;gap:8px;">
                        <button type="button" class="btn-ui" onclick="clearStuckTrades()">VYČISTIŤ ZASEKNUTÉ POZÍCIE</button>
                        <button type="button" class="btn-ui red" onclick="sellNow()">PREDAŤ VŠETKY POZÍCIE</button>
                    </div>
                </div>
                <div class="table-wrap">
                    <table class="apex-table">
                        <thead>
                            <tr>
                                <th>Pár</th>
                                <th>Čas vstupu</th>
                                <th>Vstup</th>
                                <th>Aktuálna</th>
                                <th>Ochrana (SL/BE/TTP)</th>
                                <th>Investícia</th>
                                <th>Čistý PnL</th>
                                <th>Akcia</th>
                            </tr>
                        </thead>
                        <tbody id="drawer-active-body">
                            <tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:16px;">Žiadne otvorené pozície.</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>

            <!-- DRAWER TAB 4: HISTORY & FULL LOGS -->
            <div id="d-pane-logs" class="d-pane">
                <div class="cfg-grid">
                    <div class="cfg-section">
                        <div style="display:flex;justify-content:space-between;align-items:center;">
                            <h4>História uzavretých obchodov</h4>
                            <button type="button" class="btn-ui" onclick="clearHistory()">VYČISTIŤ HISTÓRIU</button>
                        </div>
                        <div class="table-wrap" style="max-height:260px;overflow-y:auto;">
                            <table class="apex-table">
                                <thead>
                                    <tr>
                                        <th>Čas</th>
                                        <th>Pár</th>
                                        <th>Dôvod</th>
                                        <th>Čistý PnL</th>
                                    </tr>
                                </thead>
                                <tbody id="drawer-history-body">
                                    <tr><td colspan="4" style="text-align:center;color:var(--text-muted);">Žiadne uzavreté obchody.</td></tr>
                                </tbody>
                            </table>
                        </div>
                    </div>

                    <div class="cfg-section">
                        <div style="display:flex;justify-content:space-between;align-items:center;">
                            <h4>Kompletné logy systému</h4>
                            <button type="button" class="btn-ui" onclick="clearLogs()">VYČISTIŤ OKNO</button>
                        </div>
                        <div id="drawer-logs-list" style="max-height:260px;overflow-y:auto;font-family:var(--font-mono);font-size:0.75rem;color:var(--text-soft);display:flex;flex-direction:column;gap:5px;">
                            <div>Načítavam logy...</div>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <div class="toast-wrap" id="toast-wrap"></div>

    <script src="https://unpkg.com/lightweight-charts@4.2.2/dist/lightweight-charts.standalone.production.js"></script>
    <script>
        let latestState = null;
        let showAllTokens = false;

        function esc(val) {
            return String(val ?? "")
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;")
                .replace(/'/g, "&#39;");
        }

        function showToast(msg) {
            const wrap = document.getElementById("toast-wrap");
            const el = document.createElement("div");
            el.className = "toast-msg";
            el.textContent = msg;
            wrap.appendChild(el);
            setTimeout(() => el.remove(), 3200);
        }

        async function postApi(url) {
            const r = await fetch(url, { method: "POST" });
            return await r.json();
        }

        function openSettingsDrawer(tabName) {
            document.getElementById("settings-drawer").classList.add("open");
            if (tabName) switchDrawerTab(tabName);
        }

        function closeSettingsDrawer() {
            document.getElementById("settings-drawer").classList.remove("open");
        }

        function switchDrawerTab(tabName) {
            document.querySelectorAll(".d-tab").forEach(b => {
                b.classList.toggle("active", b.getAttribute("data-dtab") === tabName);
            });
            document.querySelectorAll(".d-pane").forEach(p => {
                p.classList.toggle("active", p.id === "d-pane-" + tabName);
            });
        }

        function toggleShowAllTokens() {
            showAllTokens = !showAllTokens;
            if (latestState) renderDashboard(latestState);
        }

        function buildSettingsPayloadFromDom() {
            const s = (latestState && latestState.settings) || {};
            return {
                reentry_cooldown_sec: parseInt(document.getElementById("d-cooldown").value || s.reentry_cooldown_sec || 900, 10),
                simulate_fees: document.getElementById("d-sim-fees").checked,
                taker_fee_pct: parseFloat(document.getElementById("d-fee-pct").value || s.taker_fee_pct || 0.10),
                candle_type: document.getElementById("d-candle-type").value || s.candle_type || "normal",

                strategy_mode: document.getElementById("q-strategy-mode").value || "RSI",
                rsi_enabled: (document.getElementById("q-strategy-mode").value || "RSI") === "RSI",
                rsi_len: parseInt(document.getElementById("d-rsi-len").value || s.rsi_len || 14, 10),
                rsi_buy1_enabled: document.getElementById("q-rsi-buy1-enabled").classList.contains("on"),
                rsi_buy1_level: parseFloat(document.getElementById("q-rsi-buy1").value || s.rsi_buy1_level || 30),
                rsi_buy2_enabled: document.getElementById("q-rsi-buy2-enabled").classList.contains("on"),
                rsi_buy2_level: parseFloat(document.getElementById("q-rsi-buy2").value || s.rsi_buy2_level || 40),
                rsi_buy3_enabled: document.getElementById("q-rsi-buy3-enabled").classList.contains("on"),
                rsi_buy3_level: parseFloat(document.getElementById("q-rsi-buy3").value || s.rsi_buy3_level || 50),
                rsi_sell_level: parseFloat(document.getElementById("d-rsi-sell").value || s.rsi_sell_level || 60),
                rsi_only_confirmed: document.getElementById("d-rsi-conf").checked,
                rsi_sell_exit_enabled: document.getElementById("d-rsi-sell-exit").checked,
                require_fresh_buy_after_exit: document.getElementById("d-fresh-buy").checked,
                rsi_smooth_enabled: document.getElementById("d-rsi-smooth").checked,
                rsi_smooth_type: document.getElementById("d-rsi-smooth-type").value || "EMA",
                rsi_smooth_len: parseInt(document.getElementById("d-rsi-smooth-len").value || 3, 10),

                hma_rsi_filter_enabled: document.getElementById("q-hma-filter").classList.contains("on"),
                hma_rsi_red_exit_enabled: document.getElementById("q-hma-red-exit").classList.contains("on"),
                trend_ma_type: "HMA",
                trend_ma_len: parseInt(document.getElementById("d-tma-len").value || 65, 10),
                trend_ma_src: document.getElementById("d-tma-src").value || "close",
                trend_ma_slope_bars: parseInt(document.getElementById("d-tma-slope").value || 1, 10),
                trend_ma_require_price_pos: document.getElementById("d-tma-req-pos").checked,
                trend_ma_use_neutral: document.getElementById("d-tma-neutral").checked,
                operator_notes: document.getElementById("d-notes").value || "",

                sl_enabled: document.getElementById("q-sl-enabled").classList.contains("on"),
                sl_pct: parseFloat(document.getElementById("q-sl-pct").value || s.sl_pct || 1.2),
                candle_sl_enabled: document.getElementById("d-candle-sl").checked,
                candle_sl_lookback: parseInt(document.getElementById("d-candle-sl-lb").value || 2, 10),
                be_enabled: document.getElementById("q-be-enabled").classList.contains("on"),
                be_activation_pct: parseFloat(document.getElementById("q-be-pct").value || s.be_activation_pct || 0.50),
                ttp_enabled: document.getElementById("q-ttp-enabled").classList.contains("on"),
                ttp_lock_pct: parseFloat(document.getElementById("d-ttp-lock").value || s.ttp_lock_pct || 1.0),
                ttp_trail_pct: parseFloat(document.getElementById("q-ttp-trail").value || s.ttp_trail_pct || 0.35),
            };
        }

        async function pushEngineSettings(payload, toastLabel) {
            const r = await fetch("/api/update-engine-settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const js = await r.json();
            if (js.status === "success") {
                if (toastLabel) showToast(toastLabel);
                refreshStatus();
            } else {
                showToast(js.message || "Chyba pri ukladaní");
            }
        }

        async function quickToggleSetting(key, btnEl) {
            const nextState = !btnEl.classList.contains("on");
            btnEl.classList.toggle("on", nextState);
            btnEl.textContent = nextState ? "ON" : "OFF";

            if (key === "be_enabled") {
                const row = document.getElementById("be-highlight-row");
                if (row) row.classList.toggle("highlighted", nextState);
            }
            if (key === "rsi_enabled") {
                document.getElementById("q-strategy-mode").value = nextState ? "RSI" : "HMA";
            }
            if (key === "hma_rsi_filter_enabled") {
                document.getElementById("d-hma-filter").checked = nextState;
            }
            if (key === "hma_rsi_red_exit_enabled") {
                document.getElementById("d-hma-red-exit").checked = nextState;
            }

            const payload = buildSettingsPayloadFromDom();
            payload[key] = nextState;
            await pushEngineSettings(payload, "Uložené: " + key + " → " + (nextState ? "ON" : "OFF"));
        }

        async function changeStrategyMode(mode) {
            const selected = String(mode || "RSI").toUpperCase() === "HMA" ? "HMA" : "RSI";
            document.getElementById("q-strategy-mode").value = selected;
            const payload = buildSettingsPayloadFromDom();
            payload.strategy_mode = selected;
            payload.rsi_enabled = selected === "RSI";
            await pushEngineSettings(payload, "Aktívna stratégia: " + selected);
        }

        async function quickSaveNumber(key, rawVal) {
            const val = parseFloat(rawVal);
            if (isNaN(val)) return;
            const payload = buildSettingsPayloadFromDom();
            payload[key] = val;
            if (key === "be_activation_pct") {
                document.getElementById("be-foot-desc").textContent = "BE sa aktivuje pri zisku +" + val.toFixed(2) + " % a chráni vstupnú cenu.";
            }
            await pushEngineSettings(payload, "Hodnota aktualizovaná");
        }

        async function saveAllDrawerSettings() {
            const dHmaOn = document.getElementById("d-hma-filter").checked;
            const qHmaBtn = document.getElementById("q-hma-filter");
            qHmaBtn.classList.toggle("on", dHmaOn);
            qHmaBtn.textContent = dHmaOn ? "ON" : "OFF";
            const dHmaExit = document.getElementById("d-hma-red-exit").checked;
            const qHmaExit = document.getElementById("q-hma-red-exit");
            qHmaExit.classList.toggle("on", dHmaExit);
            qHmaExit.textContent = dHmaExit ? "ON" : "OFF";

            const payload = buildSettingsPayloadFromDom();
            await pushEngineSettings(payload, "Všetky nastavenia boli uložené.");
        }

        async function toggleBot() {
            const js = await postApi("/api/toggle-bot");
            if (js.status === "success") {
                showToast(js.is_bot_active ? "Bot spustený (AKTÍVNY)" : "Bot pozastavený (STOP)");
                refreshStatus();
            }
        }

        async function toggleCompounding() {
            const js = await postApi("/api/toggle-compounding");
            if (js.status === "success") {
                showToast("Compounding: " + (js.compounding_enabled ? "ON" : "OFF"));
                refreshStatus();
            }
        }

        async function setTf(tf) {
            const js = await postApi("/api/set-tf/" + tf);
            if (js.status === "success") {
                showToast("Timeframe zmenený na " + js.tf);
                refreshStatus();
            }
        }

        async function setParallel(cnt) {
            const js = await postApi("/api/set-parallel/" + cnt);
            if (js.status === "success") {
                showToast("Max paralelných obchodov: " + cnt + "x");
                refreshStatus();
            }
        }

        async function setBudget(amt) {
            const js = await postApi("/api/set-budget/" + amt);
            if (js.status === "success") {
                showToast("Max rozpočet na obchod: " + amt + " USDC");
                refreshStatus();
            }
        }

        async function manualBuyFromDrawer() {
            const inp = document.getElementById("d-manual-coin");
            const coin = (inp.value || "").trim().toUpperCase();
            if (!coin) return;
            const js = await postApi("/api/manual-buy/" + coin);
            if (js.status === "success") {
                inp.value = "";
                showToast("Nákup odoslaný: " + js.symbol);
                refreshStatus();
            } else {
                showToast(js.message || "Chyba nákupu");
            }
        }

        async function sellSingleCoin(coin) {
            const js = await postApi("/api/sell-coin/" + coin);
            if (js.status === "success") {
                showToast("Predané: " + js.sold);
                refreshStatus();
            }
        }

        async function sellNow() {
            const js = await postApi("/api/sell-now");
            if (js.status === "success") {
                showToast("Predané všetky pozície: " + (js.sold || []).join(", "));
                refreshStatus();
            } else {
                showToast(js.message || "Žiadna pozícia na predaj");
            }
        }

        async function clearStuckTrades() {
            const js = await postApi("/api/clear-stuck-trades");
            if (js.status === "success") {
                showToast("Vyčistené zaseknuté pozície: " + (js.cleared || 0));
                refreshStatus();
            }
        }

        async function clearHistory() {
            const js = await postApi("/api/clear-history");
            if (js.status === "success") {
                showToast("História obchodov vyčistená.");
                refreshStatus();
            }
        }

        async function clearLogs() {
            await postApi("/api/clear-logs");
            showToast("Okno logov vyčistené.");
            refreshStatus();
        }

        async function resetPageFull() {
            showToast("Obnovujem dáta zo servera...");
            try { await postApi("/api/reset-page"); } catch (e) {}
            window.location.replace(window.location.pathname + "?reset=" + Date.now());
        }

        function parseHmaFromNote(note) {
            const u = String(note || "").toUpperCase();
            if (u.includes("ZELENA")) return { label: "Zelená", cls: "green" };
            if (u.includes("CERVENA")) return { label: "Červená", cls: "red" };
            return { label: "Neutrálna", cls: "orange" };
        }

        function renderDashboard(d) {
            latestState = d;
            const s = d.settings || {};
            const st = d.stats || {};
            const act = d.active_trades || {};
            const actKeys = Object.keys(act);
            const sc = d.scanner || {};
            const hist = d.history || [];
            const logs = d.logs || [];
            const ccy = d.balance_ccy || "USDC";

            // Topbar
            const active = Boolean(d.is_bot_active);
            const pill = document.getElementById("top-bot-pill");
            pill.classList.toggle("paused", !active);
            document.getElementById("top-bot-label").textContent = active ? "Bot je AKTÍVNY" : "Bot je POZASTAVENÝ";

            const mainBtn = document.getElementById("main-toggle-btn");
            mainBtn.classList.toggle("is-paused", !active);
            document.getElementById("main-toggle-icon").textContent = active ? "■" : "▶";
            document.getElementById("main-toggle-text").textContent = active ? "STOP" : "ŠTART";

            document.getElementById("top-clock").textContent = d.server_time || "--:--:--";
            document.getElementById("top-tf-val").textContent = String(d.tf || "15m").toLowerCase();

            // KPI 1: Balance
            document.getElementById("kpi-balance").textContent = Number(d.balance || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " " + ccy;
            document.getElementById("kpi-balance-sub").textContent = "Win Rate: " + Number(st.win_rate || 0).toFixed(1) + "% (" + (st.total_trades || 0) + " obchodov)";

            // KPI 2: PnL (live + realized)
            let liveUsdc = 0;
            let liveInvested = 0;
            actKeys.forEach(k => {
                liveUsdc += Number(act[k].live_pnl_usdc || 0);
                liveInvested += Number(act[k].invested_usdc || 0);
            });
            const displayPnl = actKeys.length > 0 ? liveUsdc : Number(st.total_pnl || 0);
            const displayPct = actKeys.length > 0 && liveInvested > 0
                ? (liveUsdc / liveInvested) * 100
                : (Number(d.balance || 0) > 0 ? (displayPnl / Number(d.balance)) * 100 : 0);

            const pnlEl = document.getElementById("kpi-pnl");
            const pnlPctEl = document.getElementById("kpi-pnl-pct");
            pnlEl.textContent = (displayPnl >= 0 ? "+" : "") + displayPnl.toFixed(2) + " " + ccy;
            pnlPctEl.textContent = (displayPct >= 0 ? "+" : "") + displayPct.toFixed(2) + " %";
            pnlPctEl.className = "kpi-sub " + (displayPnl >= 0 ? "green" : "red");

            // KPI 3: Open positions
            const maxPar = parseInt(s.max_parallel || 4, 10);
            document.getElementById("kpi-positions").textContent = actKeys.length + " / " + maxPar + " LONG";
            document.getElementById("kpi-positions-sub").textContent = actKeys.length > 0
                ? "(" + actKeys.map(k => act[k].market_pair).join(", ") + ")"
                : "(Žiadna otvorená pozícia)";

            // KPI 4: Protection price
            const protModes = [];
            if (s.sl_enabled) protModes.push("SL");
            if (s.be_enabled) protModes.push("BE");
            if (s.ttp_enabled) protModes.push("TTP");
            document.getElementById("kpi-stop-mode").textContent = "(" + (protModes.length ? protModes.join(" + ") : "OFF") + ")";

            if (actKeys.length > 0) {
                const firstT = act[actKeys[0]];
                const sp = Number(firstT.active_stop_price || 0);
                document.getElementById("kpi-stop-price").textContent = sp > 0 ? (sp.toFixed(4) + " " + ccy) : "Aktívna";
            } else {
                document.getElementById("kpi-stop-price").textContent = "Čaká na vstup";
            }

            // Card 1 & 2 toggles & inputs
            const setPill = (id, state) => {
                const el = document.getElementById(id);
                if (!el) return;
                el.classList.toggle("on", Boolean(state));
                el.textContent = state ? "ON" : "OFF";
            };
            setPill("q-rsi-enabled", s.rsi_enabled);
            setPill("q-rsi-buy1-enabled", s.rsi_buy1_enabled);
            setPill("q-rsi-buy2-enabled", s.rsi_buy2_enabled);
            setPill("q-rsi-buy3-enabled", s.rsi_buy3_enabled);
            setPill("q-hma-filter", s.hma_rsi_filter_enabled);
            setPill("q-hma-red-exit", s.hma_rsi_red_exit_enabled);
            const modeSelect = document.getElementById("q-strategy-mode");
            if (modeSelect && document.activeElement !== modeSelect) modeSelect.value = s.strategy_mode || (s.rsi_enabled ? "RSI" : "HMA");
            const dHmaFilter = document.getElementById("d-hma-filter");
            const dHmaExit = document.getElementById("d-hma-red-exit");
            if (dHmaFilter) dHmaFilter.checked = Boolean(s.hma_rsi_filter_enabled);
            if (dHmaExit) dHmaExit.checked = Boolean(s.hma_rsi_red_exit_enabled);
            const doc = document.getElementById("strategy-conditions-content");
            if (doc) {
                const mode = (s.strategy_mode || (s.rsi_enabled ? "RSI" : "HMA"));
                const hma = `${String(s.trend_ma_type || "HMA")}(${Number(s.trend_ma_len || 65)})`;
                const candle = s.candle_type === "heikin_ashi" ? "Heikin Ashi" : "Normal";
                const common = `<li>Timeframe: ${String(d.tf || "15m")}; sviečky: ${candle}; cooldown: ${Number(s.reentry_cooldown_sec || 0)} s.</li><li>Ochrany podľa prepínačov: SL ${s.sl_enabled ? Number(s.sl_pct).toFixed(2)+"%" : "OFF"}; BE ${s.be_enabled ? Number(s.be_activation_pct).toFixed(2)+"%" : "OFF"}; TTP ${s.ttp_enabled ? Number(s.ttp_lock_pct).toFixed(2)+"% / trailing "+Number(s.ttp_trail_pct).toFixed(2)+"%" : "OFF"}.</li><li>Limit pozícií: ${Number(s.max_parallel || 0)}; rozpočet: ${Number(s.max_budget_cap || 0)} USDC.</li>`;
                if (mode === "HMA") {
                    doc.innerHTML = `<h3>HMA STRATÉGIA – aktívna</h3><b>NÁKUP</b><ul><li>Po prepnutí na HMA sa najprv musí dokončiť reset cyklu: uzavretá sviečka pod ${hma} alebo potvrdená červená HMA.</li><li>Až potom nákup pri neskoršej uzavretej sviečke nad ${hma}, keď je HMA zelená.</li><li>Samotná cena nad zelenou HMA v čase prepnutia nestačí – bot nekupuje uprostred rozbehnutého trendu.</li><li>Na tokene nesmie byť otvorená pozícia; platí cooldown a limit pozícií.</li></ul><b>PREDAJ</b><ul><li>Uzavretá sviečka pod ${hma}, aj keď je čiara ešte zelená; ALEBO</li><li>HMA je červená.</li></ul><p>RSI podmienky sa v tomto režime nepoužívajú.</p><b>SPOLOČNÉ OCHRANY</b><ul>${common}</ul>`;
                } else {
                    const zones = [1,2,3].filter(i => s[`rsi_buy${i}_enabled`]).map(i => Number(s[`rsi_buy${i}_level`]).toFixed(1)).join(" / ") || "žiadna aktívna";
                    doc.innerHTML = `<h3>RSI STRATÉGIA – aktívna</h3><b>NÁKUP</b><ul><li>RSI(${Number(s.rsi_len || 14)}) prekročí aktívnu BUY úroveň zdola nahor: ${zones}.</li><li>HMA nákupná poistka ${s.hma_rsi_filter_enabled ? "ZAPNUTÁ – nákup iba pri zelenej "+hma : "VYPNUTÁ"}.</li><li>Platí cooldown, limit pozícií a pravidlo nového signálu po predaji.</li></ul><b>PREDAJ</b><ul><li>RSI SELL ${s.rsi_sell_exit_enabled ? "ZAPNUTÝ – prechod pod "+Number(s.rsi_sell_level).toFixed(1) : "VYPNUTÝ"}.</li><li>HMA RED EXIT ${s.hma_rsi_red_exit_enabled ? "ZAPNUTÝ – predaj po uzavretí sviečky pri červenej "+hma : "VYPNUTÝ"}.</li></ul><b>SPOLOČNÉ OCHRANY</b><ul>${common}</ul>`;
                }
            }
            setPill("q-sl-enabled", s.sl_enabled);
            setPill("q-be-enabled", s.be_enabled);
            setPill("q-ttp-enabled", s.ttp_enabled);

            const beRow = document.getElementById("be-highlight-row");
            if (beRow) beRow.classList.toggle("highlighted", Boolean(s.be_enabled));

            const syncInp = (id, val) => {
                const el = document.getElementById(id);
                if (el && document.activeElement !== el) el.value = val;
            };
            syncInp("q-rsi-buy1", Math.round(Number(s.rsi_buy1_level ?? 30)));
            syncInp("q-rsi-buy2", Math.round(Number(s.rsi_buy2_level ?? 40)));
            syncInp("q-rsi-buy3", Math.round(Number(s.rsi_buy3_level ?? 50)));
            syncInp("q-sl-pct", Number(s.sl_pct ?? 1.2).toFixed(2));
            syncInp("q-be-pct", Number(s.be_activation_pct ?? 0.5).toFixed(2));
            syncInp("q-ttp-trail", Number(s.ttp_trail_pct ?? 0.35).toFixed(2));
            document.getElementById("be-foot-desc").textContent = "BE sa aktivuje pri zisku +" + Number(s.be_activation_pct ?? 0.5).toFixed(2) + " % a chráni vstupnú cenu.";

            // Card 3: Scanner Table
            document.getElementById("scanner-updated-time").textContent = d.server_time || "--:--:--";
            const scCoins = Object.keys(sc);
            document.getElementById("scanner-count-badge").textContent = "Top " + Math.max(scCoins.length, 20);
            const limitRows = showAllTokens ? scCoins.length : 5;
            document.getElementById("toggle-all-tokens-label").textContent = showAllTokens
                ? "Zobraziť iba Top 5 tokenov ↑"
                : "Zobraziť všetkých " + (scCoins.length || 20) + " tokenov →";

            const scBody = document.getElementById("top-scanner-body");
            if (!scCoins.length) {
                scBody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:18px;">Čakám na prvé dáta zo skenera...</td></tr>';
            } else {
                scBody.innerHTML = scCoins.slice(0, limitRows).map((coin, idx) => {
                    const item = sc[coin];
                    const inTrade = coin in act;
                    const tObj = inTrade ? act[coin] : null;
                    const priceStr = Number(item.price || 0) >= 100
                        ? Number(item.price).toFixed(2)
                        : Number(item.price || 0).toFixed(4);
                    const rsiStr = (item.rsi_val !== null && item.rsi_val !== undefined) ? Number(item.rsi_val).toFixed(1) : "—";
                    const hma = parseHmaFromNote(item.signal_note);

                    const posHtml = inTrade ? '<span class="pos-pill">LONG</span>' : '<span style="color:var(--text-muted);">—</span>';
                    let resHtml = '<span style="color:var(--text-muted);">—</span>';
                    if (inTrade && tObj) {
                        const lp = Number(tObj.live_pnl_pct || 0);
                        const rCol = lp >= 0 ? "var(--green-bright)" : "var(--red)";
                        resHtml = '<span class="mono-val" style="color:' + rCol + ';font-weight:700;">' + (lp >= 0 ? "+" : "") + lp.toFixed(1) + ' %</span>';
                    }

                    let stavBadge = '<span class="stav-badge stav-outline">Čaká na signál</span>';
                    if (inTrade) {
                        stavBadge = '<span class="stav-badge stav-green">Chránené</span>';
                    } else if (item.signal === "BUY") {
                        stavBadge = '<span class="stav-badge stav-green">BUY Signál</span>';
                    } else if (item.signal === "BLOK") {
                        stavBadge = '<span class="stav-badge stav-orange">Čaká</span>';
                    }

                    return '<tr>' +
                        '<td class="mono-val" style="color:var(--text-muted);">' + (idx + 1) + '</td>' +
                        '<td><div class="token-cell"><span class="token-avatar">' + esc(coin.slice(0, 3)) + '</span><span>' + esc(item.symbol) + '</span></div></td>' +
                        '<td class="mono-val">' + priceStr + '</td>' +
                        '<td class="mono-val">' + rsiStr + '</td>' +
                        '<td><span class="hma-dot ' + hma.cls + '"></span><span>' + hma.label + '</span></td>' +
                        '<td>' + posHtml + '</td>' +
                        '<td>' + resHtml + '</td>' +
                        '<td>' + stavBadge + '</td>' +
                    '</tr>';
                }).join("");
            }

            // Card 4: Bot Status + Recent Events
            const sigLog = logs.find(l => l.toUpperCase().includes("BUY") || l.toUpperCase().includes("SIGNAL") || l.toUpperCase().includes("NAKUP"));
            const tradeLog = logs.find(l => l.toUpperCase().includes("NAKUP") || l.toUpperCase().includes("UZAVRETA"));
            document.getElementById("status-last-signal").textContent = sigLog ? sigLog.slice(0, 34) : "Čaká sa";
            document.getElementById("status-last-trade").textContent = tradeLog ? tradeLog.slice(0, 34) : (hist[0] ? hist[0].symbol + " (" + hist[0].time + ")" : "Žiadny obchod");
            document.getElementById("status-current-pill").textContent = active
                ? (actKeys.length > 0 ? "Sleduje " + actKeys.length + " pozície" : "Čaká na ďalší signál")
                : "Bot pozastavený";

            const evList = document.getElementById("recent-events-list");
            if (logs.length) {
                evList.innerHTML = logs.slice(0, 3).map((line, i) => {
                    const m = line.match(/^\[(\d{2}:\d{2})(?::\d{2})?\]\s*(.*)$/);
                    const tPart = m ? m[1] : "--:--";
                    const msgPart = m ? m[2] : line;
                    const dotColor = i === 0 ? "var(--green-bright)" : (i === 1 ? "#38bdf8" : "var(--orange-bright)");
                    return '<div class="event-item"><span class="ev-dot" style="background:' + dotColor + ';"></span><span class="ev-time">' + esc(tPart) + '</span><span style="overflow:hidden;text-overflow:ellipsis;">' + esc(msgPart) + '</span></div>';
                }).join("");
            }

            // Bottom bar
            document.getElementById("bottom-health-title").textContent = active ? "Všetko funguje správne" : "Bot je pozastavený";
            document.getElementById("bottom-health-sub").textContent = d.current_stage || "Bot je pripravený na obchodovanie.";
            document.getElementById("bottom-budget").textContent = Number(s.max_budget_cap || 1000).toLocaleString("en-US") + " " + ccy;
            document.getElementById("bottom-cooldown").textContent = Math.round(Number(s.reentry_cooldown_sec || 900) / 60) + " min";
            document.getElementById("bottom-fee").textContent = Number(s.taker_fee_pct ?? 0.10).toFixed(2) + " %";

            // Sync Drawer controls & tables
            const currentTf = String(d.tf || "15M").toUpperCase();
            document.querySelectorAll(".d-tf-btn").forEach(b => b.classList.toggle("active", b.getAttribute("data-tf") === currentTf));
            document.querySelectorAll(".d-par-btn").forEach(b => b.classList.toggle("active", parseInt(b.getAttribute("data-val"), 10) === maxPar));
            document.querySelectorAll(".d-bud-btn").forEach(b => b.classList.toggle("active", parseInt(b.getAttribute("data-val"), 10) === parseInt(s.max_budget_cap || 1000, 10)));

            const compBtn = document.getElementById("drawer-compound-btn");
            if (compBtn) {
                compBtn.textContent = "COMPOUND: " + (s.compounding_enabled ? "ON" : "OFF");
                compBtn.classList.toggle("orange", Boolean(s.compounding_enabled));
            }
            const sellAllBtn = document.getElementById("drawer-sellall-btn");
            if (sellAllBtn) sellAllBtn.disabled = actKeys.length === 0;

            const dActBody = document.getElementById("drawer-active-body");
            if (!actKeys.length) {
                dActBody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:16px;">Žiadne otvorené pozície.</td></tr>';
            } else {
                dActBody.innerHTML = actKeys.map(c => {
                    const t = act[c];
                    const u = Number(t.live_pnl_usdc || 0);
                    const p = Number(t.live_pnl_pct || 0);
                    const col = u >= 0 ? "var(--green-bright)" : "var(--red)";
                    const sp = Number(t.active_stop_price || 0);
                    return '<tr>' +
                        '<td><b>' + esc(t.market_pair) + '</b></td>' +
                        '<td class="mono-val">' + esc(t.bought_at || "--") + '</td>' +
                        '<td class="mono-val">' + Number(t.entry_price).toFixed(4) + '</td>' +
                        '<td class="mono-val">' + Number(t.current_price).toFixed(4) + '</td>' +
                        '<td class="mono-val">' + (sp > 0 ? (esc(t.active_stop_type || "SL") + " @ " + sp.toFixed(4)) : "OFF") + '</td>' +
                        '<td class="mono-val">' + Number(t.invested_usdc || 0).toFixed(2) + ' $</td>' +
                        '<td class="mono-val" style="color:' + col + ';font-weight:700;">' + (u >= 0 ? "+" : "") + p.toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)</td>' +
                        '<td><button type="button" class="btn-ui red" onclick="sellSingleCoin(\'' + esc(c) + '\')">PREDAŤ</button></td>' +
                    '</tr>';
                }).join("");
            }

            const dHistBody = document.getElementById("drawer-history-body");
            if (hist.length) {
                dHistBody.innerHTML = hist.slice(0, 30).map(h => {
                    const u = Number(h.pnl_usdc || 0);
                    const col = u >= 0 ? "var(--green-bright)" : "var(--red)";
                    return '<tr><td class="mono-val">' + esc(h.time) + '</td><td><b>' + esc(h.symbol) + '</b></td><td>' + esc(h.reason) + '</td><td class="mono-val" style="color:' + col + ';font-weight:700;">' + (u >= 0 ? "+" : "") + Number(h.pnl_pct || 0).toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)</td></tr>';
                }).join("");
            } else {
                dHistBody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--text-muted);">Žiadne uzavreté obchody.</td></tr>';
            }

            const dLogs = document.getElementById("drawer-logs-list");
            if (logs.length) {
                dLogs.innerHTML = logs.slice(0, 80).map(l => '<div>' + esc(l) + '</div>').join("");
            }
        }

        function taxToken() {
            let token = localStorage.getItem("apex_tax_token") || "";
            if (!token) {
                token = prompt("Zadaj APEX_TAX_ACCESS_TOKEN z Render:") || "";
                if (token) localStorage.setItem("apex_tax_token", token);
            }
            return token;
        }
        async function taxFetch(url, options = {}) {
            const token = taxToken();
            if (!token) throw new Error("Chýba prístupový token.");
            options.headers = Object.assign({}, options.headers || {}, {"X-APEX-TAX-TOKEN": token});
            const r = await fetch(url, options);
            if (r.status === 401) { localStorage.removeItem("apex_tax_token"); throw new Error("Token nie je správny alebo nie je nastavený v Render."); }
            if (!r.ok) throw new Error("Požiadavka zlyhala (" + r.status + ").");
            return r;
        }
        async function taxRefresh() {
            try {
                const [sr, mr] = await Promise.all([taxFetch("/api/tax/summary"), taxFetch("/api/tax/months")]);
                const sd = await sr.json(), md = await mr.json(), x = sd.summary || {};
                document.getElementById("tax-orders").textContent = x.orders ?? 0;
                document.getElementById("tax-fills").textContent = x.fills ?? 0;
                document.getElementById("tax-months-count").textContent = x.months ?? 0;
                document.getElementById("tax-last-fill").textContent = x.last_fill || "—";
                document.getElementById("tax-backup-time").textContent = x.backup_mtime || "Zatiaľ bez zálohy";
                document.getElementById("tax-backup-size").textContent = x.backup_size ? (x.backup_size/1024).toFixed(1)+" KB" : "—";
                const sel = document.getElementById("tax-month-select"), old = sel.value;
                sel.innerHTML = '<option value="">Všetky (posledných 500)</option>' + (md.months || []).map(m => '<option value="'+esc(m.month)+'">'+esc(m.month)+' · '+m.fills+' fillov</option>').join("");
                if (old) sel.value = old;
                document.getElementById("tax-auth-note").textContent = "Evidencia pripojená. Objednávky: " + x.orders + " · Fill-y: " + x.fills + ".";
                await taxLoadFills();
            } catch (e) { document.getElementById("tax-auth-note").textContent = e.message; }
        }
        async function taxLoadFills() {
            try {
                const month = document.getElementById("tax-month-select").value;
                const r = await taxFetch("/api/tax/fills" + (month ? "?month="+encodeURIComponent(month) : ""));
                const d = await r.json(), body = document.getElementById("tax-fills-body"), rows = d.fills || [];
                body.innerHTML = rows.length ? rows.map(f => '<tr style="border-bottom:1px solid var(--border-dim);"><td style="padding:8px;white-space:nowrap;">'+esc(f.fill_time)+'</td><td>'+esc(f.inst_id)+'</td><td>'+esc(f.side)+'</td><td>'+esc(f.fill_sz)+'</td><td>'+esc(f.fill_px)+'</td><td>'+esc(f.fee)+'</td><td>'+esc(f.fee_ccy)+'</td><td title="'+esc(f.trade_id)+'">'+esc(f.ord_id)+' / '+esc(f.trade_id)+'</td></tr>').join("") : '<tr><td colspan="8" style="padding:12px;color:var(--text-muted);">Zatiaľ nie sú načítané žiadne fill-y.</td></tr>';
            } catch (e) { document.getElementById("tax-fills-body").innerHTML = '<tr><td colspan="8" style="padding:12px;color:var(--text-muted);">'+esc(e.message)+'</td></tr>'; }
        }
        async function taxDownload(url, filename) {
            try {
                const r = await taxFetch(url), blob = await r.blob(), a = document.createElement("a"), u = URL.createObjectURL(blob);
                a.href = u; a.download = filename; document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(u);
            } catch(e) { alert(e.message); }
        }
        function taxDownloadAll() { taxDownload("/api/tax/export-all.csv", "apex_trade_records_all.csv"); }
        function taxDownloadMonth() {
            const m = document.getElementById("tax-month-select").value;
            if (!m) { alert("Najskôr vyber mesiac."); return; }
            taxDownload("/api/tax/export.csv?month="+encodeURIComponent(m), "apex_trade_records_"+m+".csv");
        }
        function taxDownloadDb() { taxDownload("/api/tax/backup-download", "apex_trade_history.sqlite3"); }
        async function taxBackupNow() {
            try { const r = await taxFetch("/api/tax/backup", {method:"POST"}), d = await r.json(); alert(d.status === "success" ? "Záloha bola vytvorená." : (d.message || "Záloha zlyhala.")); await taxRefresh(); }
            catch(e) { alert(e.message); }
        }


        let apexPriceChart = null, apexRsiChart = null, apexCandleSeries = null, apexHmaSeries = null, apexRsiSeries = null;
        let apexChartResizeObserver = null, apexChartSymbol = "", apexChartLastData = null, apexRsiLevelLines = [];
        let apexMeasureEnabled = false, apexMeasureFirst = null, apexTradePriceLines = [];
        function apexInitCharts() {
            if (apexPriceChart || !window.LightweightCharts) return;
            const common = { layout:{background:{color:"#09090c"},textColor:"#cbd5e1"}, grid:{vertLines:{color:"rgba(255,255,255,.045)"},horzLines:{color:"rgba(255,255,255,.045)"}}, rightPriceScale:{borderColor:"rgba(255,255,255,.12)"}, timeScale:{borderColor:"rgba(255,255,255,.12)",timeVisible:true,secondsVisible:false}, crosshair:{mode:LightweightCharts.CrosshairMode.Normal} };
            apexPriceChart = LightweightCharts.createChart(document.getElementById("apex-price-chart"), Object.assign({},common,{height:390}));
            apexCandleSeries = apexPriceChart.addCandlestickSeries({upColor:"#f4f4f5",downColor:"#050505",borderUpColor:"#f4f4f5",borderDownColor:"#f4f4f5",wickUpColor:"#f4f4f5",wickDownColor:"#f4f4f5"});
            apexHmaSeries = apexPriceChart.addLineSeries({lineWidth:2,priceLineVisible:false,lastValueVisible:true});
            apexRsiChart = LightweightCharts.createChart(document.getElementById("apex-rsi-chart"), Object.assign({},common,{height:125,rightPriceScale:{borderColor:"rgba(255,255,255,.12)",scaleMargins:{top:.08,bottom:.08}},timeScale:{visible:false}}));
            apexRsiSeries = apexRsiChart.addLineSeries({color:"#ff9824",lineWidth:2,priceLineVisible:false,lastValueVisible:true});
            apexPriceChart.subscribeClick(param => {
                if(!apexMeasureEnabled || !param.point) return;
                const price=apexCandleSeries.coordinateToPrice(param.point.y);
                if(price===null || price===undefined) return;
                if(!apexMeasureFirst) {
                    apexMeasureFirst={price:Number(price)};
                    document.getElementById("apex-measure-value").textContent="Prvý bod: "+Number(price).toPrecision(8)+" · klikni na druhý bod.";
                } else {
                    const pct=(Number(price)/apexMeasureFirst.price-1)*100;
                    document.getElementById("apex-measure-value").textContent="Zmena: "+(pct>=0?"+":"")+pct.toFixed(3)+" % · "+apexMeasureFirst.price.toPrecision(8)+" → "+Number(price).toPrecision(8);
                    apexMeasureFirst=null;
                }
            });
            apexPriceChart.timeScale().subscribeVisibleLogicalRangeChange(range => { if(range && apexRsiChart) apexRsiChart.timeScale().setVisibleLogicalRange(range); });
            apexRsiChart.timeScale().subscribeVisibleLogicalRangeChange(range => { if(range && apexPriceChart) apexPriceChart.timeScale().setVisibleLogicalRange(range); });
            if (window.ResizeObserver) {
                apexChartResizeObserver = new ResizeObserver(entries => {
                    for (const e of entries) {
                        const w = Math.max(300, Math.floor(e.contentRect.width));
                        apexPriceChart.applyOptions({width:w}); apexRsiChart.applyOptions({width:w});
                    }
                });
                apexChartResizeObserver.observe(document.getElementById("apex-price-chart"));
            }
        }
        function apexChartFit() { if(apexPriceChart) apexPriceChart.timeScale().fitContent(); if(apexRsiChart) apexRsiChart.timeScale().fitContent(); }
        async function apexChartFullscreen() {
            const el = document.getElementById("apex-chart-card");
            try { if(!document.fullscreenElement) await el.requestFullscreen(); else await document.exitFullscreen(); } catch(e) { console.warn(e); }
        }
        function apexSetChartSymbols(data) {
            const sel = document.getElementById("apex-chart-symbol");
            const active = Object.keys(data.active_trades || {});
            const scanned = Object.keys(data.scanner || {});
            const symbols = [...new Set([...active, ...scanned])];
            if (!symbols.length) return;
            const previous = apexChartSymbol || sel.value;
            sel.innerHTML = symbols.map(c => '<option value="'+esc(c)+'">'+esc(c+'-USDC')+(active.includes(c) ? ' · OPEN' : '')+'</option>').join("");
            apexChartSymbol = symbols.includes(previous) ? previous : (active[0] || symbols[0]);
            sel.value = apexChartSymbol;
            if (!sel.dataset.bound) {
                sel.addEventListener("change", () => { apexChartSymbol=sel.value; apexLoadChart(); });
                sel.dataset.bound = "1";
            }
        }
        function apexToggleMeasure() {
            apexMeasureEnabled=!apexMeasureEnabled; apexMeasureFirst=null;
            const btn=document.getElementById("apex-measure-btn");
            btn.textContent=apexMeasureEnabled?"MERANIE: ON":"MERANIE";
            document.getElementById("apex-measure-value").textContent=apexMeasureEnabled?"Klikni na prvý bod grafu.":"Meranie vypnuté.";
        }
        function apexRenderOpenSummaries(data) {
            const box=document.getElementById("apex-open-summaries");
            const act=data.active_trades||{};
            const keys=Object.keys(act);
            box.innerHTML=keys.map(c=>{
                const t=act[c], pnl=Number(t.live_pnl_pct||0), color=pnl>=0?"#19d66b":"#ef4444";
                return '<button class="apex-open-summary '+(c===apexChartSymbol?'active':'')+'" type="button" onclick="apexChartSymbol=\''+esc(c)+'\';document.getElementById(\'apex-chart-symbol\').value=\''+esc(c)+'\';apexLoadChart();apexRenderOpenSummaries(window._apexStatusData||{});">'+esc(c)+' · '+(pnl>=0?"+":"")+pnl.toFixed(2)+'%</button>';
            }).join("");
        }
        function apexTfSeconds(tf) {
            const m=String(tf||"").toLowerCase().match(/^(\d+)(m|h|d)$/);
            if(!m) return 60;
            return Number(m[1])*(m[2]==="h"?3600:(m[2]==="d"?86400:60));
        }
        async function apexLoadChart() {
            if (!apexChartSymbol) return;
            if (!window.LightweightCharts) { document.getElementById("apex-chart-meta").textContent="Grafická knižnica sa nenačítala."; return; }
            apexInitCharts();
            try {
                const r = await fetch("/api/chart/"+encodeURIComponent(apexChartSymbol)+"?t="+Date.now(),{cache:"no-store"});
                const d = await r.json();
                if(!r.ok || d.error) throw new Error(d.error || "Grafové dáta nie sú dostupné.");
                apexChartLastData=d;
                const segments=d.trade_segments || [];
                const activeSeg=segments.find(x=>x.active);
                const candleData=(d.candles||[]).map(c=>{
                    let color="#f4f4f5", border="#f4f4f5", wick="#f4f4f5";
                    const tfSeconds = apexTfSeconds(d.timeframe);
                    for(const seg of segments) {
                        if(seg.entry_ts && (c.time + tfSeconds) > seg.entry_ts && (!seg.exit_ts || c.time < seg.exit_ts)) {
                            color="#19d66b"; border="#19d66b"; wick="#19d66b";
                        }
                        if(seg.exit_ts && c.time <= seg.exit_ts && (c.time + tfSeconds) > seg.exit_ts) {
                            color="#ef4444"; border="#ef4444"; wick="#ef4444";
                        }
                    }
                    return Object.assign({},c,{color,borderColor:border,wickColor:wick});
                });
                apexCandleSeries.setData(candleData);
                apexTradePriceLines.forEach(line => { try { apexCandleSeries.removePriceLine(line); } catch(e) {} });
                apexTradePriceLines = (d.trade_levels||[]).map(level => apexCandleSeries.createPriceLine({
                    price:level.price,color:level.color,lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,
                    axisLabelVisible:true,title:level.title
                }));
                apexHmaSeries.setData(d.hma||[]);
                const pulse=document.getElementById("apex-hma-pulse-dot");
                const lastHma=(d.hma||[]).length?(d.hma||[])[(d.hma||[]).length-1]:null;
                if(lastHma) {
                    const x=apexPriceChart.timeScale().timeToCoordinate(lastHma.time);
                    const y=apexHmaSeries.priceToCoordinate(lastHma.value);
                    if(x!==null && y!==null) {
                        pulse.style.display="block"; pulse.style.left=x+"px"; pulse.style.top=y+"px";
                        pulse.style.background=lastHma.color; pulse.style.boxShadow="0 0 10px "+lastHma.color;
                    } else pulse.style.display="none";
                } else pulse.style.display="none";
                apexRsiSeries.setData(d.rsi||[]);
                const markers=[];
                for(const seg of segments) {
                    if(seg.entry_ts) {
                        const t=(d.candles||[]).find(c=>c.time<=seg.entry_ts && c.time+apexTfSeconds(d.timeframe)>seg.entry_ts) || (d.candles||[]).find(c=>c.time>=seg.entry_ts);
                        if(t) markers.push({time:t.time,position:"belowBar",color:"#19d66b",shape:"arrowUp",text:"BUY fill"});
                    }
                    if(seg.exit_ts) {
                        const t=(d.candles||[]).find(c=>c.time<=seg.exit_ts && c.time+apexTfSeconds(d.timeframe)>seg.exit_ts) || (d.candles||[]).find(c=>c.time>=seg.exit_ts);
                        if(t) markers.push({time:t.time,position:"aboveBar",color:"#ef4444",shape:"arrowDown",text:"SELL fill"});
                    }
                }
                apexCandleSeries.setMarkers(markers.sort((a,b)=>a.time-b.time));
                const levels=d.rsi_levels||[30,40,50];
                apexRsiLevelLines.forEach(line => { try { apexRsiSeries.removePriceLine(line); } catch(e) {} });
                apexRsiLevelLines = levels.map((value,idx) => apexRsiSeries.createPriceLine({
                    price:value,color:"rgba(255,255,255,.35)",lineWidth:1,
                    lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:true,
                    title:"BUY"+(idx+1)
                }));
                apexRsiLevelLines.push(apexRsiSeries.createPriceLine({
                    price:50,color:"rgba(255,255,255,.14)",lineWidth:1,
                    lineStyle:LightweightCharts.LineStyle.Dotted,axisLabelVisible:false,title:""
                }));
                document.getElementById("apex-chart-meta").textContent=d.symbol+" · "+d.timeframe.toUpperCase()+" · "+d.source;
                document.getElementById("apex-chart-candle-mode").textContent=d.candle_mode;
                document.getElementById("apex-chart-hma-label").innerHTML='<span class="hma-pulse '+(d.hma_color==="ZELENA"?"green":"red")+'"></span>HMA('+d.hma_length+') '+d.hma_color;
                document.getElementById("apex-chart-rsi-label").textContent="RSI("+d.rsi_length+") · BUY "+levels.join(" / ");
                document.getElementById("apex-chart-trade-label").textContent=activeSeg?"OTVORENÝ · zelená zóna":(segments.length?"HISTÓRIA":"BEZ OBCHODU");
                if(!apexPriceChart._fitDone) { apexChartFit(); apexPriceChart._fitDone=true; }
            } catch(e) { document.getElementById("apex-chart-meta").textContent=e.message; }
        }

        async function refreshStatus() {
            try {
                const r = await fetch("/api/status?t=" + Date.now(), { cache: "no-store" });
                if (!r.ok) return;
                const data = await r.json();
                renderDashboard(data);
                window._apexStatusData=data;
                apexSetChartSymbols(data);
                apexRenderOpenSummaries(data);
                if (!window._apexChartRefreshAt || Date.now()-window._apexChartRefreshAt>15000) {
                    window._apexChartRefreshAt=Date.now();
                    apexLoadChart();
                }
            } catch (e) {
                console.error("Status fetch error:", e);
            }
        }

        refreshStatus();
        setInterval(refreshStatus, 4000);
        setInterval(apexLoadChart, 15000);
    </script>
</body>
</html>"""

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    template = Template(HTML_TEMPLATE_CONTENT)
    rendered = template.render(
        IS_BOT_ACTIVE=IS_BOT_ACTIVE,
        CURRENT_TIMEFRAME=CURRENT_TIMEFRAME,
        CURRENT_STAGE=CURRENT_STAGE,
        SETTINGS=SETTINGS,
    )
    return HTMLResponse(
        content=rendered,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/status")
async def get_status():
    _prune_old_logs()
    balance = await fetch_account_capital("USDC")
    return JSONResponse({
        "is_bot_active": IS_BOT_ACTIVE,
        "tf": CURRENT_TIMEFRAME,
        "current_stage": CURRENT_STAGE,
        "balance": round(balance, 2),
        "balance_ccy": ACTIVE_BALANCE_CCY,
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
