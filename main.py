Import Asyncio importná základňa64 from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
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

# Rezim: OKX_SIMULATED=1 -> DEMO (x-simulated-trading), OKX_SIMULATED=0 -> LIVE (realne peniaze!)
OKX_SIMULATED = os.getenv("OKX_SIMULATED", "1").strip()
# Sukromne poziadavky (zostatok, nakup, predaj). Pre ucet v EEA (Slovensko) je spravna adresa eea.okx.com
_env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
OKX_DEMO_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or ("www.okx.com" in _env_demo_url and OKX_SIMULATED == "1")) else _env_demo_url
# Verejne trhove data (live sviecky ako v TradingView, tickery, instrumenty) -> OKX Live
OKX_PUBLIC_URL = os.getenv("OKX_PUBLIC_URL", "https://www.okx.com").strip().rstrip("/")

# --- BEZPECNOST DASHBOARDU + LIVE POISTKY ---
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin").strip()
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
LIVE_TRADING_CONFIRM = os.getenv("LIVE_TRADING_CONFIRM", "").strip().upper()
MAX_SPREAD_PCT = max(0.01, float(os.getenv("MAX_SPREAD_PCT", "0.25") or "0.25"))
MIN_VOL_USDC_24H = max(0.0, float(os.getenv("MIN_VOL_USDC_24H", "2000000") or "2000000"))
ORDER_CONFIRM_TIMEOUT_SEC = 8.0


def live_trading_allowed() -> tuple[bool, str]:
    """V LIVE rezime sa neodosle ziadna objednavka, kym nie su splnene obe poistky."""
    if OKX_SIMULATED == "1":
        return True, ""
    if LIVE_TRADING_CONFIRM != "YES":
        return False, "LIVE rezim: chyba LIVE_TRADING_CONFIRM=YES (objednavky zablokovane)"
    if not DASHBOARD_PASSWORD:
        return False, "LIVE rezim: chyba DASHBOARD_PASSWORD (objednavky zablokovane)"
    return True, ""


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
    "rsi_enabled": True,
    "rsi_len": 14,
    "rsi_buy_level": 40.0,
    "rsi_buy1_enabled": True,
    "rsi_buy1_level": 30.0,
    "rsi_buy2_enabled": True,
    "rsi_buy2_level": 40.0,
    "rsi_buy3_enabled": True,
    "rsi_buy3_level": 50.0,
    "hma_buy1_filter_enabled": False,
    "hma_buy2_filter_enabled": False,
    "hma_buy3_filter_enabled": True,
    "hma_filter_type": "HMA",
    "hma_filter_len": 65,
    "hma_filter_slope_bars": 1,
    "hma_filter_require_price_pos": True,
    "rsi_sell_level": 60.0,
    "rsi_only_confirmed": True,
    "rsi_sell_exit_enabled": True,
    "rsi_sell_exit_migrated_v2": True,
    "rsi_smooth_enabled": False,
    "rsi_smooth_type": "EMA",
    "rsi_smooth_len": 3,
    "operator_notes": "",
    "sl_enabled": True,
    "sl_pct": 1.2,
    "candle_sl_enabled": False,
    "candle_sl_lookback": 2,
    "ttp_enabled": True,
    "ttp_lock_pct": 1.0,
    "ttp_trail_pct": 0.35,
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
    global SETTINGS, ACTIVE_TRADES, LAST_EXECUTED_SIGNAL_CANDLE_TS, LAST_EXECUTED_SELL_CANDLE_TS, AWAITING_FRESH_BUY_AFTER_EXIT, RSI_WAS_BELOW_BUY_LEVEL, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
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
            if str(SETTINGS.get("rsi_smooth_type", "EMA")).upper() not in {"EMA", "RMA", "SMA"}:
                SETTINGS["rsi_smooth_type"] = "EMA"
            SETTINGS["rsi_smooth_len"] = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
            SETTINGS["operator_notes"] = str(SETTINGS.get("operator_notes") or "")
            SETTINGS["rsi_buy1_enabled"] = bool(SETTINGS.get("rsi_buy1_enabled", True))
            SETTINGS["rsi_buy2_enabled"] = bool(SETTINGS.get("rsi_buy2_enabled", True))
            SETTINGS["rsi_buy3_enabled"] = bool(SETTINGS.get("rsi_buy3_enabled", True))
            SETTINGS["rsi_buy1_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy1_level"), 30.0)))
            SETTINGS["rsi_buy2_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy2_level"), 40.0)))
            SETTINGS["rsi_buy3_level"] = max(5.0, min(100.0, safe_float(SETTINGS.get("rsi_buy3_level"), 50.0)))
            SETTINGS["hma_buy1_filter_enabled"] = bool(SETTINGS.get("hma_buy1_filter_enabled", False))
            SETTINGS["hma_buy2_filter_enabled"] = bool(SETTINGS.get("hma_buy2_filter_enabled", False))
            SETTINGS["hma_buy3_filter_enabled"] = bool(SETTINGS.get("hma_buy3_filter_enabled", True))
            req_hma_type = str(SETTINGS.get("hma_filter_type", "HMA")).upper().strip()
            if req_hma_type not in {"SMA", "EMA", "HMA", "WMA", "TMA", "RMA"}:
                req_hma_type = "HMA"
            SETTINGS["hma_filter_type"] = req_hma_type
            SETTINGS["hma_filter_len"] = max(2, min(500, int(safe_float(SETTINGS.get("hma_filter_len"), 65))))
            SETTINGS["hma_filter_slope_bars"] = max(1, min(10, int(safe_float(SETTINGS.get("hma_filter_slope_bars"), 1))))
            SETTINGS["hma_filter_require_price_pos"] = bool(SETTINGS.get("hma_filter_require_price_pos", True))
            SETTINGS["candle_sl_enabled"] = bool(SETTINGS.get("candle_sl_enabled", False))
            SETTINGS["candle_sl_lookback"] = max(1, min(3, int(safe_float(SETTINGS.get("candle_sl_lookback"), 2))))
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
    threading.Thread(target=_send_telegram_sync, args=(text, reply_markup), daemon=True).start()


def _send_telegram_sync(text: str, reply_markup: dict | None = None):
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
    "8m": ("1m", 8),
    "45m": ("15m", 3),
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
    # OKX vyzaduje hodinove intervaly velkym H (1H/2H/4H)
    path_and_query = re.sub(r"(bar=)(\d+)h(?=&|$)", lambda m: f"{m.group(1)}{m.group(2)}H", path_and_query, flags=re.I)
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
            detail = ""
            try:
                d0 = (parsed.get("data") or [{}])[0]
                if isinstance(d0, dict) and d0.get("sMsg"):
                    detail = f" | {d0.get('sMsg')} (sCode={d0.get('sCode')})"
            except Exception:
                detail = ""
            return {
                "code": str(parsed.get("code", "-1")),
                "msg": f"[{target_base}] {parsed.get('msg', 'Neznama chyba OKX')} (code={parsed.get('code')}){detail}",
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

    if method.upper() != "GET":
        return first_res

    is_transient_503 = str(first_res.get("code")) in {"503", "-1"} or "503" in str(first_res.get("msg", ""))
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
                    avail = safe_float(item.get("availBal"), 0.0)
                    cash = safe_float(item.get("cashBal"), 0.0)
                    eq = safe_float(item.get("eq"), 0.0)
                    best_val = max(avail, cash, eq)
                    if best_val > balances_by_ccy.get(item_ccy, 0.0):
                        balances_by_ccy[item_ccy] = best_val

            if balances_by_ccy.get(preferred, 0.0) > 0:
                ACTIVE_BALANCE_CCY = preferred
                val = balances_by_ccy[preferred]
                _BALANCE_CACHE[preferred] = (now_ts, val, ACTIVE_BALANCE_CCY)
                return val

            for fallback_ccy in ["USDC", "USDT"]:
                if balances_by_ccy.get(fallback_ccy, 0.0) > 0:
                    ACTIVE_BALANCE_CCY = fallback_ccy
                    val = balances_by_ccy[fallback_ccy]
                    _BALANCE_CACHE[preferred] = (now_ts, val, ACTIVE_BALANCE_CCY)
                    return val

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
    entry_ts: float | None = None,
    exit_ts: float | None = None,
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
        "entry_ts": int(entry_ts) if entry_ts and entry_ts > 0 else None,
        "exit_ts": int(exit_ts) if exit_ts and exit_ts > 0 else int(time.time()),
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
                if vol_ccy >= MIN_VOL_USDC_24H:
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


def _compute_sma_float_series(values: list[float], period: int) -> list[float]:
    n = len(values)
    if n == 0 or period <= 1:
        return list(values)
    out = [values[0]] * n
    acc = 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= period:
            acc -= values[i - period]
        if i >= period - 1:
            out[i] = acc / period
        else:
            out[i] = acc / (i + 1)
    return out


def _compute_ema_float_series(values: list[float], period: int) -> list[float]:
    n = len(values)
    if n == 0 or period <= 1:
        return list(values)
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _compute_rma_float_series(values: list[float], period: int) -> list[float]:
    n = len(values)
    if n == 0 or period <= 1:
        return list(values)
    alpha = 1.0 / period
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def _compute_wma_float_series(values: list[float], period: int) -> list[float]:
    n = len(values)
    if n == 0 or period <= 1:
        return list(values)
    denom = period * (period + 1) / 2.0
    out = list(values)
    for i in range(period - 1, n):
        window = values[i - period + 1 : i + 1]
        weighted = sum((idx + 1) * val for idx, val in enumerate(window))
        out[i] = weighted / denom
    return out


def _compute_tma_float_series(values: list[float], period: int) -> list[float]:
    if not values or period <= 1:
        return list(values)
    len1 = max(1, math.ceil(period / 2))
    len2 = max(1, math.floor(period / 2) + 1)
    s1 = _compute_sma_float_series(values, len1)
    return _compute_sma_float_series(s1, len2)


def _compute_hma_float_series(values: list[float], period: int) -> list[float]:
    n = len(values)
    if n == 0 or period <= 2:
        return list(values)
    half_len = max(1, math.floor(period / 2))
    sqrt_len = max(1, int(round(math.sqrt(period))))
    wma_half = _compute_wma_float_series(values, half_len)
    wma_full = _compute_wma_float_series(values, period)
    diff = [2.0 * h - f for h, f in zip(wma_half, wma_full)]
    return _compute_wma_float_series(diff, sqrt_len)


def compute_trend_ma_series(values: list[float], ma_type: str = "HMA", period: int = 65) -> list[float]:
    mode = str(ma_type or "HMA").upper().strip()
    p = max(2, min(500, int(period)))
    if mode == "SMA":
        return _compute_sma_float_series(values, p)
    if mode == "EMA":
        return _compute_ema_float_series(values, p)
    if mode == "WMA":
        return _compute_wma_float_series(values, p)
    if mode == "TMA":
        return _compute_tma_float_series(values, p)
    if mode == "RMA":
        return _compute_rma_float_series(values, p)
    return _compute_hma_float_series(values, p)


def _is_zone_hma_filter_enabled(zone_name: str) -> bool:
    z = str(zone_name or "").upper().strip()
    if z == "BUY1":
        return bool(SETTINGS.get("hma_buy1_filter_enabled", False))
    if z == "BUY2":
        return bool(SETTINGS.get("hma_buy2_filter_enabled", False))
    if z == "BUY3":
        return bool(SETTINGS.get("hma_buy3_filter_enabled", True))
    return False


def is_buy_zone_hma_bullish(closes: list[float], zone_name: str) -> tuple[bool, str]:
    if not _is_zone_hma_filter_enabled(zone_name):
        return True, ""

    ma_type = str(SETTINGS.get("hma_filter_type", "HMA")).upper().strip()
    if ma_type not in {"SMA", "EMA", "HMA", "WMA", "TMA", "RMA"}:
        ma_type = "HMA"
    ma_len = max(2, min(500, int(safe_float(SETTINGS.get("hma_filter_len"), 65))))
    slope_bars = max(1, min(10, int(safe_float(SETTINGS.get("hma_filter_slope_bars"), 1))))
    require_price_pos = bool(SETTINGS.get("hma_filter_require_price_pos", True))

    if not closes or len(closes) <= slope_bars + 2:
        return True, ""

    ma_series = compute_trend_ma_series(closes, ma_type=ma_type, period=ma_len)
    curr_ma = ma_series[-1]
    prev_ma = ma_series[-1 - slope_bars]
    curr_close = closes[-1]

    is_rising = curr_ma > prev_ma
    is_bull = is_rising and (not require_price_pos or curr_close >= curr_ma)

    if is_bull:
        return True, ""

    pos_note = " a cena pod ciarou" if (require_price_pos and curr_close < curr_ma) else ""
    z_lbl = str(zone_name or "BUY").upper().strip()
    return False, f"{z_lbl} blokovany: {ma_type}({ma_len}) je cervena (bearish{pos_note})"


def compute_candle_wick_sl_sync(
    okx_symbol: str,
    bar_tf: str,
    entry_price: float,
    lookback: int = 2,
    use_ha: bool = False,
    only_conf: bool = True,
) -> float | None:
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

                if buy_signal and matched_buy_zone:
                    hma_ok, hma_reason = is_buy_zone_hma_bullish(closes, matched_buy_zone)
                    if not hma_ok:
                        buy_signal = False
                        block_reason = hma_reason

                if buy_signal and tf_norm in SUB_15M_TIMEFRAMES:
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
            if bool(SETTINGS.get("rsi_smooth_enabled", False)):
                st_lbl = str(SETTINGS.get("rsi_smooth_type", "EMA")).upper()
                sl_lbl = max(1, min(30, int(safe_float(SETTINGS.get("rsi_smooth_len"), 3))))
                smooth_tag = f" [{st_lbl}({sl_lbl})]"
            hma_t_lbl = str(SETTINGS.get("hma_filter_type", "HMA")).upper()
            hma_l_lbl = max(2, min(500, int(safe_float(SETTINGS.get("hma_filter_len"), 65))))
            z_flags = [
                f"B1:{'ON' if bool(SETTINGS.get('hma_buy1_filter_enabled', False)) else 'OFF'}",
                f"B2:{'ON' if bool(SETTINGS.get('hma_buy2_filter_enabled', False)) else 'OFF'}",
                f"B3:{'ON' if bool(SETTINGS.get('hma_buy3_filter_enabled', True)) else 'OFF'}",
            ]
            hma_tag = f" | {hma_t_lbl}({hma_l_lbl}) [{','.join(z_flags)}]"
            signal_note = f"[{candle_mode_tag}] RSI({rsi_len}){smooth_tag}: {rsi_curr:.2f} (pred {rsi_prev:.2f}) | Buy>{zones_summary} / Sell<{sell_level:.0f} [{conf_tag}]{hma_tag}{filter_15m_info}"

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
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "buy_zone": "", "sell": False, "sell_reason": "", "block_reason": "", "signal_note": "CHYBA", "signal_candle_ts": ""}


async def evaluate_strategy(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_strategy_sync, symbol, bar_tf, exit_only_for_active)


# ==============================================================================
# VYKONAVANIE OBCHODOV (EXEKUCIA NAKUPU A PREDAJA NA OKX DEMO UCTE)
# ==============================================================================

TRANSIENT_CODES = {"-1", "429", "503", "50001", "50013", "50026"}


def _is_transient_error(code: str, msg: str) -> bool:
    m = str(msg).lower()
    return str(code) in TRANSIENT_CODES or any(k in m for k in ("timed out", "timeout", "temporarily", "busy", "too many", " 502", " 503", " 504"))


async def okx_get_order(inst_id: str, cl_ord_id: str) -> dict | None:
    res = await okx_request("GET", f"/api/v5/trade/order?instId={inst_id}&clOrdId={cl_ord_id}")
    if res.get("code") == "0" and res.get("data"):
        return res["data"][0]
    return None


async def place_order_confirmed(
    inst_id: str,
    side: str,
    sz: str | None,
    cl_prefix: str,
    tgt_ccy: str | None = None,
    client_order_id: str | None = None,
) -> dict:
    """Odosle JEDNU market objednavku, idempotentne (clOrdId) a pocka na realny stav z burzy.

    - pri timeoute/5xx najprv over, ci objednavka na burze uz nie je (ziadne duplicity v histori)
    - ak existuje clOrdId z predchadzajuceho pokusu, pouzije sa tato objednavka a nezadava sa nova
    - vrati skutocnu priemernu cenu, vyplnene mnozstvo a realny poplatok
    """
    base_ccy = inst_id.split("-")[0].upper()
    cl_id = client_order_id or (cl_prefix + uuid.uuid4().hex[:24])
    order = await okx_get_order(inst_id, cl_id) if client_order_id else None

    if order is None:
        if not sz:
            return {"ok": False, "transient": False, "msg": "Prazdne mnozstvo objednavky", "cl_ord_id": cl_id}
        body = {"instId": inst_id, "tdMode": "cash", "side": side, "ordType": "market", "sz": sz, "clOrdId": cl_id}
        if tgt_ccy:
            body["tgtCcy"] = tgt_ccy
        res = await okx_request("POST", "/api/v5/trade/order", json.dumps(body))
        if res.get("code") != "0":
            code, msg = str(res.get("code")), str(res.get("msg"))
            if not _is_transient_error(code, msg):
                return {"ok": False, "transient": False, "msg": msg, "cl_ord_id": cl_id}
            await asyncio.sleep(1.5)
            order = await okx_get_order(inst_id, cl_id)
            if order is None:
                return {"ok": False, "transient": True, "msg": msg, "cl_ord_id": cl_id}

    terminal = {"filled", "canceled", "mmp_canceled"}
    deadline = time.time() + ORDER_CONFIRM_TIMEOUT_SEC
    while time.time() < deadline:
        fresh = await okx_get_order(inst_id, cl_id)
        if fresh:
            order = fresh
        if order and str(order.get("state")) in terminal:
            break
        await asyncio.sleep(0.5)

    if order is None:
        return {"ok": False, "transient": True, "msg": "Objednavku sa nepodarilo overit na burze", "cl_ord_id": cl_id}

    if str(order.get("state")) not in terminal:
        await okx_request("POST", "/api/v5/trade/cancel-order", json.dumps({"instId": inst_id, "clOrdId": cl_id}))
        await asyncio.sleep(0.6)
        order = (await okx_get_order(inst_id, cl_id)) or order

    state = str(order.get("state", ""))
    filled = safe_float(order.get("accFillSz"), 0.0)
    avg_px = safe_float(order.get("avgPx"), 0.0)
    fee = abs(safe_float(order.get("fee"), 0.0))
    fee_ccy = str(order.get("feeCcy", "")).upper()
    if filled <= 0:
        return {"ok": False, "transient": True, "msg": f"Objednavka bez fillu (state={state})", "cl_ord_id": cl_id, "state": state}

    net_sz = filled
    fee_usdc = 0.0
    fee_in_base = False
    if fee_ccy == base_ccy:
        fee_usdc = fee * avg_px
        if side == "buy":
            net_sz = max(0.0, filled - fee)
            fee_in_base = True
    elif fee_ccy in {"USDC", "USDT"}:
        fee_usdc = fee

    return {
        "ok": True, "transient": False, "msg": "", "cl_ord_id": cl_id, "ord_id": str(order.get("ordId", "")),
        "state": state, "filled_sz": filled, "net_sz": net_sz, "avg_px": avg_px,
        "fee_usdc": fee_usdc, "fee_in_base": fee_in_base,
    }



async def execute_autonomous_buy(okx_symbol: str, source: str = "AUTO", signal_candle_ts: str = "", buy_zone: str = ""):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_EXECUTED_SIGNAL_CANDLE_TS
    async with trade_lock:
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0]
        max_allowed = int(SETTINGS.get("max_parallel", 4))

        if coin_name in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_allowed:
            return
        if signal_candle_ts and LAST_EXECUTED_SIGNAL_CANDLE_TS.get(coin_name) == signal_candle_ts:
            return

        allowed, why = live_trading_allowed()
        if not allowed:
            log_block_throttled(okx_symbol, why, cooldown_sec=300.0)
            return

        # skutocny dostupny USDC (nie cache) a rovnomerne rozdelenie medzi VOLNE sloty
        free_capital = await fetch_coin_available_balance("USDC")
        if free_capital is None:
            free_capital = await fetch_account_capital("USDC", force_refresh=True)
        budget_cap = safe_float(SETTINGS.get("max_budget_cap"), 1000.0)
        slots_left = max(1, max_allowed - len(ACTIVE_TRADES))
        allocated_capital_base = free_capital / slots_left

        if SETTINGS.get("compounding_enabled", False):
            safe_budget = allocated_capital_base * 0.98
        else:
            safe_budget = min(allocated_capital_base * 0.98, budget_cap)

        if safe_budget < 5.0:
            log_event(f"Nedostatok prostriedkov na ucte: {free_capital:.2f} USDC")
            return

        ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={okx_symbol}")
        if ticker_res.get("code") != "0" or not ticker_res.get("data"):
            log_event(f"Nepodarilo sa ziskat live cenu pre {okx_symbol}")
            return

        t0 = ticker_res["data"][0]
        bid_px = safe_float(t0.get("bidPx"), 0.0)
        ask_px = safe_float(t0.get("askPx"), 0.0)
        ref_price = ask_px if ask_px > 0 else safe_float(t0.get("last"), 0.0)
        if ref_price <= 0:
            return
        if bid_px > 0 and ask_px > 0:
            spread_pct = (ask_px - bid_px) / ask_px * 100.0
            if spread_pct > MAX_SPREAD_PCT:
                DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + 120.0
                log_block_throttled(okx_symbol, f"Spread {spread_pct:.2f}% > limit {MAX_SPREAD_PCT:.2f}% (nelikvidny book)", cooldown_sec=300.0)
                return

        raw_amount = safe_budget / ref_price
        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
        if not formatted_sz:
            log_event(f"Mnozstvo pre {okx_symbol} nedosahuje minimum burzy minSz ({min_sz})")
            return

        res = await place_order_confirmed(okx_symbol, "buy", formatted_sz, "apexb", tgt_ccy="base_ccy")
        if not res.get("ok"):
            cooldown = 90.0 if res.get("transient") else DEMO_REJECTED_COOLDOWN_SEC
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + cooldown
            log_event(f"Par {okx_symbol} odmietnuty ({res.get('msg')}) - pauza {int(cooldown // 60) or 1} min.")
            return

        # skutocne udaje z burzy (nie odhad z tickera)
        current_price = res["avg_px"] if res["avg_px"] > 0 else ref_price
        filled_gross = res["filled_sz"]
        coin_amount = res["net_sz"]
        actual_spent_usdc = filled_gross * current_price
        real_entry_fee = res["fee_usdc"]
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        if real_entry_fee > 0:
            entry_fee_est = round(real_entry_fee, 4)
            total_fee_est = round(real_entry_fee * 2.0, 4)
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

        LAST_TRADE_TIME[coin_name] = time.time()
        if signal_candle_ts:
            LAST_EXECUTED_SIGNAL_CANDLE_TS[coin_name] = signal_candle_ts
        AWAITING_FRESH_BUY_AFTER_EXIT[coin_name] = False
        RSI_WAS_BELOW_BUY_LEVEL[coin_name] = False
        _BALANCE_CACHE.clear()

        zone_suffix = f" · {buy_zone}" if buy_zone else ""
        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "ttp_active": False,
            "candle_sl_active": candle_sl_active,
            "candle_sl_lookback": candle_sl_lookback,
            "active_stop_price": initial_stop,
            "amount": coin_amount,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "bought_at": get_sk_time_str(),
            "bought_at_ts": int(time.time()),
            "market_pair": okx_symbol,
            "invested_usdc": actual_spent_usdc,
            "entry_fee_usdc": entry_fee_est,
            "entry_fee_real": real_entry_fee,
            "entry_fee_embedded": bool(res.get("fee_in_base")),
            "entry_order_id": res.get("ord_id", ""),
            "entry_cl_ord_id": res.get("cl_ord_id", ""),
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

        rezim = "DEMO" if OKX_SIMULATED == "1" else "LIVE"
        log_event(
            f"NAKUP [{source}{zone_suffix}] [{CURRENT_TIMEFRAME}/{mode_label}] [{rezim}]: {okx_symbol} @ {current_price:.4f} USDC | "
            f"Investicia: {actual_spent_usdc:.2f} USDC{sl_info}",
            persist=True,
        )
        send_telegram_msg(
            "\n".join([
                f"<b>NAKUP [{source}{zone_suffix} · {CURRENT_TIMEFRAME}/{mode_label}] [{rezim}]</b>",
                f"<b>Par:</b> {okx_symbol}",
                f"<b>Vstup:</b> {current_price:.4f}",
                f"<b>Investicia:</b> {actual_spent_usdc:.2f} USDC",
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


async def close_trade_position(coin: str, reason: str, sell_candle_ts: str = ""):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_EXECUTED_SELL_CANDLE_TS
    async with trade_lock:
        if coin not in ACTIVE_TRADES:
            return
        trade = ACTIVE_TRADES[coin]
        now_ts = time.time()
        if now_ts < safe_float(trade.get("sell_retry_after"), 0.0):
            return

        allowed, why = live_trading_allowed()
        if not allowed:
            log_block_throttled(trade["market_pair"], why, cooldown_sec=300.0)
            return

        symbol = trade["market_pair"]
        closed = False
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
            pending_id = trade.get("pending_sell_cl_ord_id")

            fmt_sz = None
            if not pending_id:
                real_avail = await fetch_coin_available_balance(coin)
                if real_avail is not None:
                    if real_avail < min_sz:
                        trade["reconciliation_required"] = True
                        trade["execution_status"] = "DUST_OR_BALANCE_MISMATCH"
                        trade["sell_retry_after"] = now_ts + 120.0
                        log_event(f"Pozicia {symbol} ma na OKX len {real_avail} (minSz {min_sz}); ponechavam ju v evidencii na kontrolu.", persist=True)
                        save_persistent_data()
                        return
                    sell_amount = min(sell_amount, real_avail)
                fmt_sz = format_amount(sell_amount, lot_sz, min_sz)
                if not fmt_sz:
                    trade["reconciliation_required"] = True
                    trade["execution_status"] = "SELL_SIZE_BELOW_MIN"
                    trade["sell_retry_after"] = now_ts + 120.0
                    log_event(f"Predaj {symbol}: mnozstvo {sell_amount} nespda lot/min pravidla burzy; vyzaduje kontrolu.", persist=True)
                    save_persistent_data()
                    return
                # ID objednavky sa ulozi PRED odoslanim: pri vypadku/timeoute sa NEZADA druha predajna objednavka
                pending_id = "apexs" + uuid.uuid4().hex[:24]
                trade["pending_sell_cl_ord_id"] = pending_id
                save_persistent_data()

            res = await place_order_confirmed(symbol, "sell", fmt_sz, "apexs", client_order_id=pending_id)
            if not res.get("ok"):
                fail_cnt = int(trade.get("sell_fail_count", 0)) + 1
                trade["sell_fail_count"] = fail_cnt
                trade["sell_retry_after"] = now_ts + (30.0 if fail_cnt < 10 else 180.0)
                if not res.get("transient"):
                    trade.pop("pending_sell_cl_ord_id", None)
                if fail_cnt >= 10:
                    trade["reconciliation_required"] = True
                    trade["execution_status"] = "SELL_FAILED_NEEDS_RECONCILIATION"
                    log_event(f"Predaj {symbol} zlyhal {fail_cnt}x ({res.get('msg')}) - pozicia zostava v evidencii; vyzaduje kontrolu OKX.", persist=True)
                else:
                    log_event(f"Predaj {symbol} vratil chybu ({res.get('msg')}) - pokus #{fail_cnt}/10.", persist=True)
                save_persistent_data()
                return

            exit_px = res["avg_px"] if res["avg_px"] > 0 else curr_p
            sold = res["filled_sz"]
            total_amount = safe_float(trade["amount"], 0.0)
            remaining = total_amount - sold
            trade["realized_proceeds_usdc"] = safe_float(trade.get("realized_proceeds_usdc"), 0.0) + sold * exit_px
            trade["realized_fee_usdc"] = safe_float(trade.get("realized_fee_usdc"), 0.0) + res["fee_usdc"]
            trade.pop("pending_sell_cl_ord_id", None)

            if remaining >= max(min_sz, lot_sz) and sold < total_amount * 0.995:
                # ciastocne vyplnenie: pozicia ostava, zvysok sa dopredava dalsim cyklom
                trade["amount"] = remaining
                trade["sell_retry_after"] = now_ts + 5.0
                log_event(f"Predaj {symbol} ciastocne vyplneny ({sold} z {total_amount}); zvysok {remaining} ostava v pozicii.", persist=True)
                save_persistent_data()
                return

            closed = True
            if sell_candle_ts:
                LAST_EXECUTED_SELL_CANDLE_TS[coin] = sell_candle_ts

            invested = safe_float(trade.get("invested_usdc"), trade["amount"] * trade["entry_price"])
            proceeds = trade["realized_proceeds_usdc"]
            exit_fee_real = trade["realized_fee_usdc"]
            entry_fee_real = safe_float(trade.get("entry_fee_real"), 0.0)
            if exit_fee_real > 0 and entry_fee_real > 0:
                total_fee_usdc = entry_fee_real + exit_fee_real
                embedded = bool(trade.get("entry_fee_embedded", False))
                pnl_usdc = proceeds - invested - exit_fee_real - (0.0 if embedded else entry_fee_real)
                gross_pnl_usdc = pnl_usdc + total_fee_usdc
            else:
                gross_pnl_usdc = proceeds - invested
                _, _, total_fee_usdc = calc_simulated_fee_metrics(invested, proceeds)
                pnl_usdc = gross_pnl_usdc - total_fee_usdc
            gross_pnl_pct = (gross_pnl_usdc / invested * 100.0) if invested > 0 else 0.0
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
                entry_ts=safe_float(trade.get("bought_at_ts"), 0.0),
                exit_ts=time.time(),
            )
            LAST_TRADE_TIME[coin] = time.time()
            AWAITING_FRESH_BUY_AFTER_EXIT[coin] = True
            RSI_WAS_BELOW_BUY_LEVEL[coin] = False
            _BALANCE_CACHE.clear()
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
            if closed and coin in ACTIVE_TRADES:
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
            rsi_sell_exit_enabled = bool(SETTINGS.get("rsi_sell_exit_enabled", True))

            for coin in list(ACTIVE_TRADES.keys()):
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

                active_stop_price = 0.0
                is_candle_sl = False
                if ttp_enabled and ttp_active:
                    floor_price = entry_p * (1.0 + ttp_lock_pct / 100.0)
                    trail_price = highest_p * (1.0 - ttp_trail_pct / 100.0)
                    active_stop_price = max(floor_price, trail_price)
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
                    if is_candle_sl:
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

                ttp_tag = f" | TTP LOCK: {active_stop_price:.4f}" if (ttp_enabled and ttp_active) else (f" | SL: {active_stop_price:.4f}" if active_stop_price > 0 else "")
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
    if ACTIVE_TRADES:
        log_event(f"Obnovenych {len(ACTIVE_TRADES)} otvorenych pozicii z pamate: {', '.join(ACTIVE_TRADES.keys())}", persist=True)
    await update_top_liquid_symbols()
    mode_lbl = "HEIKIN-ASHI" if str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi" else "NORMALNE"
    log_event(f"APEX RSI LONG ENGINE ({len(TOP_LIQUID_SYMBOLS)} symbolov · {CURRENT_TIMEFRAME}/{mode_lbl} · Live data / Demo ucet) spusteny | Stav: {STATE_FILE}", persist=True)
    _ok, _why = live_trading_allowed()
    log_event(f"REZIM: {'DEMO (simulovany obchod)' if OKX_SIMULATED == '1' else 'LIVE (REALNE PENIAZE)'} | objednavky {'povolene' if _ok else 'ZABLOKOVANE: ' + _why}", persist=True)
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX RSI LONG ENGINE ({len(TOP_LIQUID_SYMBOLS)} symbolov · {CURRENT_TIMEFRAME}/{mode_lbl}) spusteny!")
    try:
        yield
    finally:
        save_persistent_data()
        for task in (monitor_task, scanner_task, updater_task):
            task.cancel()
        await asyncio.gather(monitor_task, scanner_task, updater_task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def dashboard_basic_auth(request: Request, call_next):
    """HTTP Basic auth pre cely dashboard aj /api/* (Telegram webhook ma vlastny secret)."""
    if not DASHBOARD_PASSWORD or request.url.path == "/api/telegram-webhook":
        return await call_next(request)
    authorized = False
    hdr = request.headers.get("authorization", "")
    if hdr.lower().startswith("basic "):
        try:
            user, _, pwd = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
            authorized = (
                hmac.compare_digest(user.encode("utf-8"), DASHBOARD_USER.encode("utf-8"))
                and hmac.compare_digest(pwd.encode("utf-8"), DASHBOARD_PASSWORD.encode("utf-8"))
            )
        except Exception:
            authorized = False
    if not authorized:
        return PlainTextResponse("Unauthorized", status_code=401, headers={"WWW-Authenticate": 'Basic realm="APEX"'})
    return await call_next(request)


# ==============================================================================
# API ENDPOINTY PRE OVLADANIE Z DASHBOARDU A TELEGRAMU
# ==============================================================================

@app.post("/api/telegram-webhook")
async def telegram_webhook(request: Request):
    try:
        secret_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        live_mode = OKX_SIMULATED != "1"
        if (WEBHOOK_SECRET or live_mode) and (not WEBHOOK_SECRET or secret_hdr != WEBHOOK_SECRET):
            return JSONResponse({"status": "unauthorized"}, status_code=401)
        data = await request.json()
        incoming_chat_id = ""
        if "callback_query" in data:
            incoming_chat_id = str(data["callback_query"].get("message", {}).get("chat", {}).get("id", "")).strip()
        elif "message" in data:
            incoming_chat_id = str(data["message"].get("chat", {}).get("id", "")).strip()
        if (TELEGRAM_CHAT_ID or live_mode) and incoming_chat_id != TELEGRAM_CHAT_ID:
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

        SETTINGS["rsi_enabled"] = bool(p.get("rsi_enabled", SETTINGS["rsi_enabled"]))
        SETTINGS["rsi_len"] = max(2, min(100, int(p.get("rsi_len", SETTINGS["rsi_len"]))))
        SETTINGS["rsi_buy1_enabled"] = bool(p.get("rsi_buy1_enabled", SETTINGS.get("rsi_buy1_enabled", True)))
        SETTINGS["rsi_buy1_level"] = max(5.0, min(100.0, float(p.get("rsi_buy1_level", SETTINGS.get("rsi_buy1_level", 30.0)))))
        SETTINGS["rsi_buy2_enabled"] = bool(p.get("rsi_buy2_enabled", SETTINGS.get("rsi_buy2_enabled", True)))
        SETTINGS["rsi_buy2_level"] = max(5.0, min(100.0, float(p.get("rsi_buy2_level", SETTINGS.get("rsi_buy2_level", 40.0)))))
        SETTINGS["rsi_buy3_enabled"] = bool(p.get("rsi_buy3_enabled", SETTINGS.get("rsi_buy3_enabled", True)))
        SETTINGS["rsi_buy3_level"] = max(5.0, min(100.0, float(p.get("rsi_buy3_level", SETTINGS.get("rsi_buy3_level", 50.0)))))
        SETTINGS["rsi_buy_level"] = SETTINGS["rsi_buy2_level"]
        SETTINGS["hma_buy1_filter_enabled"] = bool(p.get("hma_buy1_filter_enabled", SETTINGS.get("hma_buy1_filter_enabled", False)))
        SETTINGS["hma_buy2_filter_enabled"] = bool(p.get("hma_buy2_filter_enabled", SETTINGS.get("hma_buy2_filter_enabled", False)))
        SETTINGS["hma_buy3_filter_enabled"] = bool(p.get("hma_buy3_filter_enabled", SETTINGS.get("hma_buy3_filter_enabled", True)))
        req_hma_type = str(p.get("hma_filter_type", SETTINGS.get("hma_filter_type", "HMA"))).upper().strip()
        if req_hma_type in {"SMA", "EMA", "HMA", "WMA", "TMA", "RMA"}:
            SETTINGS["hma_filter_type"] = req_hma_type
        SETTINGS["hma_filter_len"] = max(2, min(500, int(p.get("hma_filter_len", SETTINGS.get("hma_filter_len", 65)))))
        SETTINGS["hma_filter_slope_bars"] = max(1, min(10, int(p.get("hma_filter_slope_bars", SETTINGS.get("hma_filter_slope_bars", 1)))))
        SETTINGS["hma_filter_require_price_pos"] = bool(p.get("hma_filter_require_price_pos", SETTINGS.get("hma_filter_require_price_pos", True)))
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
        if "operator_notes" in p:
            SETTINGS["operator_notes"] = str(p.get("operator_notes") or "")[:4000]

        SETTINGS["sl_enabled"] = bool(p.get("sl_enabled", SETTINGS["sl_enabled"]))
        SETTINGS["sl_pct"] = max(0.05, min(50.0, float(p.get("sl_pct", SETTINGS["sl_pct"]))))
        SETTINGS["candle_sl_enabled"] = bool(p.get("candle_sl_enabled", SETTINGS.get("candle_sl_enabled", False)))
        SETTINGS["candle_sl_lookback"] = max(1, min(3, int(p.get("candle_sl_lookback", SETTINGS.get("candle_sl_lookback", 2)))))
        SETTINGS["ttp_enabled"] = bool(p.get("ttp_enabled", SETTINGS["ttp_enabled"]))
        SETTINGS["ttp_lock_pct"] = max(0.05, min(50.0, float(p.get("ttp_lock_pct", SETTINGS["ttp_lock_pct"]))))
        SETTINGS["ttp_trail_pct"] = max(0.05, min(25.0, float(p.get("ttp_trail_pct", SETTINGS["ttp_trail_pct"]))))

        if prev_mode != SETTINGS["candle_type"]:
            MARKET_SCANNER_CACHE.clear()

        mode_lbl = "HEIKIN-ASHI" if SETTINGS["candle_type"] == "heikin_ashi" else "NORMALNE"
        b1_lbl = f"{SETTINGS['rsi_buy1_level']}" if SETTINGS["rsi_buy1_enabled"] else "OFF"
        b2_lbl = f"{SETTINGS['rsi_buy2_level']}" if SETTINGS["rsi_buy2_enabled"] else "OFF"
        b3_lbl = f"{SETTINGS['rsi_buy3_level']}" if SETTINGS["rsi_buy3_enabled"] else "OFF"
        hma_zones_lbl = (
            f"B1:{'ON' if SETTINGS['hma_buy1_filter_enabled'] else 'OFF'}/"
            f"B2:{'ON' if SETTINGS['hma_buy2_filter_enabled'] else 'OFF'}/"
            f"B3:{'ON' if SETTINGS['hma_buy3_filter_enabled'] else 'OFF'}"
        )
        hma_lbl = f"{SETTINGS['hma_filter_type']}({SETTINGS['hma_filter_len']}) [{hma_zones_lbl}]"
        csl_lbl = f"{SETTINGS['candle_sl_lookback']}sv ({'ON' if SETTINGS['candle_sl_enabled'] else 'OFF'})"
        save_persistent_data()
        log_event(
            f"Strategia & nastavenia ulozene | Sviecky: {mode_lbl} | RSI({SETTINGS['rsi_len']}) Buy1>{b1_lbl} / Buy2>{b2_lbl} / Buy3>{b3_lbl} [Trend: {hma_lbl}] / Sell<{SETTINGS['rsi_sell_level']} "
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
    hma_zones_lbl = (
        f"B1:{'ON' if SETTINGS.get('hma_buy1_filter_enabled', False) else 'OFF'}/"
        f"B2:{'ON' if SETTINGS.get('hma_buy2_filter_enabled', False) else 'OFF'}/"
        f"B3:{'ON' if SETTINGS.get('hma_buy3_filter_enabled', True) else 'OFF'}"
    )
    hma_lbl = f"{SETTINGS.get('hma_filter_type', 'HMA')}({SETTINGS.get('hma_filter_len', 65)}) [{hma_zones_lbl}]"

    header_lines = [
        "======================================================================",
        "APEX RSI LONG ENGINE — EXPORT LOGOV (POSLEDNYCH 24 HODIN)",
        f"Vygenerovane: {now_dt.strftime('%Y-%m-%d %H:%M:%S')} (Europe/Bratislava)",
        f"Stav motora: {'ACTIVE' if IS_BOT_ACTIVE else 'PAUSED'} | TF: {CURRENT_TIMEFRAME} | Sviecky: {mode_lbl} | Zostatok: {_BALANCE_CACHE.get('USDC', (0, 0.0, ACTIVE_BALANCE_CCY))[1]:.2f} {ACTIVE_BALANCE_CCY}",
        f"Statistiky: Obchodov={stats['total_trades']} ({stats['wins']}W/{stats['losses']}L) | WinRate={stats['win_rate']}% | Net PnL={stats['total_pnl']:+.2f} $",
        f"Nastavenia: Sviecky={mode_lbl} | RSI({SETTINGS['rsi_len']}) Buy1>{b1_lbl} / Buy2>{b2_lbl} / Buy3>{b3_lbl} [Trend: {hma_lbl}] / Sell<{SETTINGS['rsi_sell_level']} (SellExit={'ON' if SETTINGS['rsi_sell_exit_enabled'] else 'OFF'}) | SL={SETTINGS['sl_pct']}% ({'ON' if SETTINGS['sl_enabled'] else 'OFF'}) | Knot SL={SETTINGS.get('candle_sl_lookback', 2)}sv ({'ON' if SETTINGS.get('candle_sl_enabled', False) else 'OFF'}) | TTP Lock={SETTINGS['ttp_lock_pct']}% / Trail={SETTINGS['ttp_trail_pct']}% ({'ON' if SETTINGS['ttp_enabled'] else 'OFF'})",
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
    if coin_upper not in ACTIVE_TRADES:
        return JSONResponse({"status": "success", "sold": symbol})
    return JSONResponse({"status": "error", "message": f"Predaj {symbol} nebol potvrdeny; pozicia zostava evidovana."})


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
        if coin not in ACTIVE_TRADES:
            sold.append(symbol)
    remaining = list(ACTIVE_TRADES.keys())
    return JSONResponse({"status": "success" if not remaining else "partial", "sold": sold, "remaining": remaining})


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
            color-scheme: dark;
            --bg-canvas: #0B0D10;
            --bg-surface: #13171D;
            --bg-subtle: #1B222B;
            --border-line: #252D37;
            --border-strong: #3B4654;

            --text-main: #E8EDF3;
            --text-muted: #A0AAB7;
            --text-faint: #6F7B89;

            --accent-orange: #E7A64B;
            --accent-orange-bg: rgba(231, 166, 75, 0.12);
            --accent-green: #35D07F;
            --accent-green-bright: #35D07F;
            --accent-green-bg: rgba(53, 208, 127, 0.13);
            --accent-red: #F06B72;
            --accent-red-bg: rgba(240, 107, 114, 0.13);

            --font-sans: "Inter", -apple-system, sans-serif;
            --font-mono: "JetBrains Mono", monospace;
        }

        [data-theme="dark"] { color-scheme: dark; }
        [data-theme="light"] {
            color-scheme: light;
            --bg-canvas: #F4F6F8;
            --bg-surface: #FFFFFF;
            --bg-subtle: #EEF1F4;
            --border-line: #DCE2E8;
            --border-strong: #AEB9C5;
            --text-main: #17202B;
            --text-muted: #596675;
            --text-faint: #84909D;
            --accent-orange: #B96A16;
            --accent-orange-bg: rgba(185, 106, 22, 0.10);
            --accent-green: #138A52;
            --accent-green-bright: #20A765;
            --accent-green-bg: rgba(32, 167, 101, 0.12);
            --accent-red: #C83E49;
            --accent-red-bg: rgba(200, 62, 73, 0.10);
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

        /* Live OKX market chart - display only, no trading decisions */
        .market-chart-panel { padding: 16px 18px; }
        .market-chart-head { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:10px; }
        .market-chart-title { display:flex; align-items:center; gap:10px; font-weight:700; letter-spacing:.02em; flex-wrap:wrap; }
        .market-live-dot { width:8px; height:8px; border-radius:50%; background:var(--accent-green); box-shadow:0 0 10px rgba(53,208,127,.55); display:inline-block; }
        .market-controls { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
        .market-controls input, .market-controls select { min-height:34px; border:1px solid var(--border-line); border-radius:7px; background:var(--bg-subtle); color:var(--text-main); padding:6px 9px; font:600 .75rem var(--font-mono); }
        .market-controls input { width:125px; text-transform:uppercase; }
        .market-tf-bar { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; padding:8px 10px; margin-bottom:10px; background:var(--bg-subtle); border:1px solid var(--border-line); border-radius:8px; }
        .market-tf-buttons { display:flex; align-items:center; gap:4px; flex-wrap:wrap; }
        .chart-tf-btn { padding:4px 8px; font-size:0.65rem; border-radius:5px; }
        .chart-nav-actions { display:flex; align-items:center; gap:5px; flex-wrap:wrap; }
        .market-measure-banner { display:none; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; padding:7px 11px; margin-bottom:10px; background:rgba(38,198,218,0.09); border:1px solid rgba(38,198,218,0.35); border-radius:8px; font:.72rem var(--font-mono); color:#D8F6FA; }
        .market-measure-banner.active { display:flex; }
        .market-quote-row { display:flex; align-items:flex-end; gap:20px; flex-wrap:wrap; margin:4px 0 12px; }
        .market-last { font:700 clamp(1.35rem,3vw,2rem) var(--font-mono); letter-spacing:-.04em; }
        .market-meta { color:var(--text-muted); font: .72rem var(--font-mono); display:flex; gap:16px; flex-wrap:wrap; }
        .market-tv-box { position:relative; border:1px solid #232A36; border-radius:10px; overflow:hidden; background:#131722; user-select:none; -webkit-user-select:none; }
        .market-chart-wrap { position:relative; height:380px; min-height:300px; width:100%; border-bottom:1px solid #2A3241; cursor:grab; touch-action:none; }
        .market-chart-wrap.dragging, .market-rsi-wrap.dragging { cursor:grabbing; }
        .market-chart-wrap.measuring, .market-rsi-wrap.measuring { cursor:crosshair; }
        #market-chart, #market-rsi-chart { display:block; width:100%; height:100%; }
        .market-tv-overlay-top { position:absolute; top:10px; left:14px; z-index:2; pointer-events:none; display:flex; flex-direction:column; gap:3px; font:.72rem var(--font-mono); text-shadow:0 1px 2px rgba(0,0,0,.75); }
        .market-tv-overlay-row { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
        .market-tv-overlay-title { color:#D1D4DC; font-weight:700; }
        .market-tv-overlay-val { font-weight:700; }
        .market-jump-live-btn { position:absolute; right:84px; bottom:12px; z-index:3; display:none; padding:5px 10px; font-size:0.66rem; border-radius:6px; box-shadow:0 4px 14px rgba(0,0,0,.45); }
        .market-jump-live-btn.visible { display:inline-flex; }
        .market-rsi-wrap { position:relative; height:210px; min-height:165px; width:100%; cursor:grab; touch-action:none; }
        .market-tv-overlay-rsi { position:absolute; top:8px; left:14px; z-index:2; pointer-events:none; display:flex; align-items:center; gap:8px; flex-wrap:wrap; font:.72rem var(--font-mono); text-shadow:0 1px 2px rgba(0,0,0,.75); }
        .market-rsi-head { display:none; }
        #market-rsi-value { color:#EAECEF; font-weight:700; }
        .market-rsi-legend { margin-left:auto; color:var(--text-faint); }
        .market-chart-legend { display:flex; gap:16px; flex-wrap:wrap; padding:10px 2px 2px; color:var(--text-muted); font:.68rem var(--font-mono); }
        .market-chart-legend span { display:inline-flex; align-items:center; gap:6px; }
        .legend-line { display:inline-block; width:18px; height:2.5px; background:#26C6DA; }
        .green-legend { background:#26C6DA; } .red-legend { background:#F23645; }
        .candle-tv-swatch { display:inline-block; width:9px; height:12px; background:#F3F5F8; border:1.5px solid #E68A2E; border-radius:1px; }
        .market-chart-foot { display:flex; justify-content:space-between; gap:10px; color:var(--text-faint); font:.68rem var(--font-mono); padding-top:8px; flex-wrap:wrap; }
        @media (max-width:650px) { .market-chart-panel { padding:12px; } .market-chart-wrap { height:285px; } .market-rsi-wrap { height:135px; } .market-quote-row { gap:10px; } .market-controls { width:100%; } .market-controls input { flex:1; } }

        /* APEX minimal terminal refinement */
        body { padding: 22px clamp(12px, 2.2vw, 30px) 48px; background-image: radial-gradient(ellipse at 50% -18%, rgba(62, 91, 122, .16), transparent 58%); }
        .container { max-width: 1500px; gap: 16px; }
        .header, .ribbon, .status-line, .kpi-item, .panel { border-radius: 12px; box-shadow: 0 8px 26px rgba(0,0,0,.12); }
        .header { padding: 18px 22px; border-color: rgba(126,148,174,.18); }
        .brand-title { letter-spacing: .015em; font-size: 1.02rem; }
        .brand-badge { border-radius: 999px; padding: 4px 10px; background: rgba(53,208,127,.13); color: var(--accent-green); border: 1px solid rgba(53,208,127,.25); }
        .btn { border-radius: 8px; padding: 8px 12px; transition: transform .15s ease, border-color .15s ease, background .15s ease; }
        .btn:hover { transform: translateY(-1px); }
        .btn-orange { background: #C58B3B; border-color: #C58B3B; }
        .btn-green { background: #35D07F; border-color: #35D07F; }
        .ribbon { padding: 12px 16px; }
        .status-line { border-left-width: 3px; }
        .kpi-grid { gap: 14px; }
        .kpi-item { padding: 18px 20px; border-color: rgba(126,148,174,.18); }
        .kpi-val { font-size: clamp(1.2rem, 2vw, 1.65rem); letter-spacing: -.035em; }
        .section { gap: 10px; }
        .section-title { letter-spacing: .025em; }
        .panel { border-color: rgba(126,148,174,.18); }
        th { background: var(--bg-subtle); }
        td, th { padding: 12px 15px; }
        .tag { border-radius: 999px; padding: 4px 9px; }
        .logs { line-height: 1.65; }
        .toast { border-radius: 9px; box-shadow: 0 8px 24px rgba(0,0,0,.24); }
        ::-webkit-scrollbar { width: 9px; height: 9px; }
        ::-webkit-scrollbar-thumb { background: #3B4654; border-radius: 20px; }
        ::-webkit-scrollbar-track { background: transparent; }
        @media (max-width: 760px) {
            body { padding: 10px 9px 28px; }
            .header { padding: 14px; }
            .actions { width: 100%; }
            .actions .btn { flex: 1 1 auto; justify-content: center; }
            .brand-sub { gap: 8px 12px; }
            .table-scroll { overflow-x: auto; }
            table { min-width: 680px; }
        }

        /* Complete APEX dashboard layout */
        body { padding:0; min-height:100vh; background:#080C12; color:#EAF0F7; }
        .app-shell { min-height:100vh; display:grid; grid-template-columns:216px minmax(0,1fr); }
        .sidebar { position:sticky; top:0; height:100vh; display:flex; flex-direction:column; padding:24px 14px 18px; background:linear-gradient(180deg,#101722 0%,#0B111A 100%); border-right:1px solid #202B39; }
        .side-brand { text-align:center; padding:2px 8px 26px; border-bottom:1px solid #202B39; }
        .brand-mark { width:52px; height:52px; margin:0 auto 10px; display:grid; place-items:center; border-radius:16px; color:#F3BD55; font-size:35px; font-weight:800; background:linear-gradient(145deg,#293342,#111923); border:1px solid #39475A; box-shadow:0 8px 25px #0007; }
        .side-brand-name { font-weight:800; font-size:15px; letter-spacing:.09em; }
        .side-brand-sub { margin-top:5px; color:#7F91A7; font-size:10px; letter-spacing:.16em; }
        .side-nav { display:grid; gap:7px; padding:22px 0; }
        .side-link { display:flex; align-items:center; gap:12px; min-height:44px; padding:0 13px; border-radius:10px; color:#9BAABD; text-decoration:none; font-size:13px; font-weight:600; transition:.18s ease; }
        .side-link:hover,.side-link.active { color:#35D98B; background:linear-gradient(90deg,#0D4937aa,#12352D44); }
        .side-link.active { box-shadow:inset 3px 0 #28D887; }
        .nav-icon { width:20px; text-align:center; font-size:19px; color:inherit; }
        .sidebar-status { margin-top:auto; padding:14px 13px; display:grid; grid-template-columns:12px 1fr; gap:5px 8px; align-items:center; border:1px solid #243849; border-radius:12px; background:#0C1A20; color:#35D98B; font-size:12px; }
        .sidebar-status small { grid-column:2; color:#8798A9; font-size:10px; }
        .sidebar-foot { padding:16px 3px 0; color:#536477; font:9px var(--font-mono); letter-spacing:.12em; text-align:center; }
        .workspace { min-width:0; padding:22px clamp(16px,2.1vw,32px) 42px; }
        .container { max-width:1660px; gap:17px; }
        .header { position:relative; padding:15px 20px; border:1px solid #202B39; border-radius:15px; background:linear-gradient(110deg,#141D29,#101720 70%); box-shadow:0 12px 32px #0003; }
        .brand-title { font-family:var(--font-sans); font-size:15px; letter-spacing:.02em; }
        .brand-sub { gap:8px 15px; font-family:var(--font-sans); font-size:10px; }
        .brand-badge { border-radius:99px; padding:4px 10px; background:#103A2B; color:#38DC91; border:1px solid #1C8055; }
        .actions { gap:7px; }
        .btn { border-radius:9px; padding:8px 12px; font-family:var(--font-sans); font-size:10px; }
        .btn-orange { background:#D39A42; border-color:#D39A42; }
        .btn-green { background:#18B875; border-color:#18B875; color:#04150D; }
        .btn-red { background:#C84C59; border-color:#C84C59; }
        .ribbon { padding:10px 14px; border-radius:12px; background:#101720; border-color:#202B39; }
        .ribbon-label { font-family:var(--font-sans); }
        .status-line { padding:11px 15px; border-radius:11px; background:#101A21; border:1px solid #1D3D34; border-left:3px solid #27CF82; font-family:var(--font-sans); }
        .kpi-grid { gap:13px; }
        .kpi-item { position:relative; min-height:112px; padding:17px 19px; overflow:hidden; border:1px solid #202B39; border-radius:14px; background:linear-gradient(145deg,#151F2B,#101720); box-shadow:0 10px 25px #0002; }
        .kpi-item:after { content:""; position:absolute; width:95px; height:95px; right:-32px; bottom:-48px; border-radius:50%; background:#1C9B6B22; filter:blur(7px); }
        .kpi-label { font-family:var(--font-sans); letter-spacing:.08em; }
        .kpi-val { font-family:var(--font-sans); font-size:clamp(20px,2vw,27px); letter-spacing:-.04em; }
        .kpi-sub { font-family:var(--font-sans); font-size:10px; }
        .section { gap:9px; }
        .section-head { padding:0 2px; }
        .section-title { font-family:var(--font-sans); font-size:13px; letter-spacing:.015em; }
        .section-dot { width:8px; height:8px; border-radius:50%; background:#27D68A; box-shadow:0 0 10px #27D68A66; }
        .panel { border:1px solid #202B39; border-radius:13px; background:#101720; box-shadow:0 10px 28px #0002; }
        .settings-row { padding:14px 17px; }
        .settings-cat { color:#D9A44D; font-family:var(--font-sans); font-size:10px; }
        .fields { gap:12px 17px; font-size:11px; }
        .input-num,.select-ctl,.notes-area { border-radius:7px; background:#0B1119; border-color:#2A394B; }
        .table-scroll { max-height:330px; }
        table { font-family:var(--font-sans); font-size:11px; }
        th { padding:12px 14px; background:#151F2B; font-family:var(--font-sans); font-size:9px; letter-spacing:.08em; }
        td { padding:12px 14px; border-bottom-color:#1D2936; }
        tr:hover td { background:#172330; }
        .tag { border-radius:99px; padding:4px 9px; }
        .tag-green { background:#103C2C; color:#42D995; border:1px solid #1A6949; }
        .tag-red { background:#421F29; color:#FF7A84; border:1px solid #73313B; }
        .tag-orange { background:#45351D; color:#E9B85F; border:1px solid #705226; }
        .tag-muted { background:#202B38; color:#A0AFBF; }
        .logs { height:190px; padding:14px 17px; font-size:10px; }
        .toast { border-radius:10px; }
        #overview { scroll-margin-top:20px; }
        #strategy,#positions,#scanner,#history,#logs { scroll-margin-top:20px; }
        @media(max-width:1050px) { .app-shell { grid-template-columns:76px minmax(0,1fr); } .sidebar { padding:18px 8px; } .side-brand-name,.side-brand-sub,.side-link:not(.active) { font-size:0; } .side-brand-name,.side-brand-sub { display:none; } .side-link { justify-content:center; padding:0; font-size:0; } .side-link .nav-icon { font-size:20px; } .sidebar-status { grid-template-columns:1fr; justify-items:center; padding:10px 3px; } .sidebar-status b,.sidebar-status small { display:none; } .sidebar-foot { font-size:0; } }
        @media(max-width:720px) { .app-shell { display:block; } .sidebar { position:relative; height:auto; padding:10px 12px; border-right:0; border-bottom:1px solid #202B39; } .side-brand { display:none; } .side-nav { display:flex; overflow-x:auto; gap:5px; padding:0; } .side-link { min-width:43px; min-height:40px; } .sidebar-status,.sidebar-foot { display:none; } .workspace { padding:12px 10px 28px; } .header { padding:13px; } .brand-sub { display:none; } .actions { width:100%; } .actions .btn { flex:1 1 auto; justify-content:center; } .kpi-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } .kpi-item { min-height:96px; padding:13px; } .kpi-val { font-size:19px; } .table-scroll { overflow-x:auto; } table { min-width:680px; } }
        @media(max-width:420px) { .kpi-grid { grid-template-columns:1fr; } }
    </style>
</head>
<body>
    <div class="app-shell">
        <aside class="sidebar" aria-label="Hlavná navigácia">
            <div class="side-brand">
                <div class="brand-mark">A</div>
                <div class="side-brand-name">APEX ENGINE</div>
                <div class="side-brand-sub">RSI LONG ENGINE</div>
            </div>
            <nav class="side-nav">
                <a class="side-link active" href="#overview"><span class="nav-icon">⌂</span>Prehľad</a>
                <a class="side-link" href="#market-live-section"><span class="nav-icon">⌁</span>Live trh</a>
                <a class="side-link" href="#scanner"><span class="nav-icon">▥</span>Skener</a>
                <a class="side-link" href="#positions"><span class="nav-icon">▤</span>Pozície</a>
                <a class="side-link" href="#history"><span class="nav-icon">◷</span>História</a>
                <a class="side-link" href="#strategy"><span class="nav-icon">⚙</span>Nastavenia</a>
                <a class="side-link" href="#logs"><span class="nav-icon">≋</span>Logy</a>
            </nav>
            <div class="sidebar-status">
                <span class="pulse-dot"></span><b>Demo režim</b>
                <small>OKX · stav systému</small>
                <small id="side-stage">{{ CURRENT_STAGE }}</small>
            </div>
            <div class="sidebar-foot">APEX · TRADING TERMINAL</div>
        </aside>
        <main class="workspace">
    <div class="container">
        <header class="header">
            <div class="brand-wrap">
                <div class="brand-title">
                    <span>ALGO_TRADING // APEX ENGINE</span>
                    <span class="brand-badge" id="header-candle-badge">{% if SETTINGS.candle_type == 'heikin_ashi' %}HEIKIN-ASHI{% else %}NORMÁLNE{% endif %}</span>
                </div>
                <div class="brand-sub">
                    <span>ZOSTATOK: <b id="header-balance">-- USDC</b></span>
                    <span>DATA: <b>OKX LIVE</b></span>
                    <span>TF: <b id="header-tf">{{ CURRENT_TIMEFRAME }}</b></span>
                    <span>SVIEČKY: <b id="header-candle-type">{% if SETTINGS.candle_type == 'heikin_ashi' %}HA{% else %}NORM{% endif %}</b></span>
                    <span>PARALELNE: <b id="header-parallel">{{ SETTINGS.max_parallel }}x</b></span>
                    <span>MAX ROZPOCET: <b id="header-budget">{{ SETTINGS.max_budget_cap|int }} USDC</b></span>
                </div>
            </div>

            <div class="actions">
                <button class="btn" id="theme-btn" onclick="toggleTheme()">REŽIM: TMAVÝ</button>
                <a class="btn btn-orange" href="/api/download-logs-24h" download>STIAHNUŤ LOGY 24H</a>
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

        <section class="section" id="market-live-section">
            <div class="section-head">
                <div class="section-title"><span class="section-dot"></span>LIVE TRH · OKX</div>
                <span class="tag tag-green"><span class="market-live-dot"></span> VEREJNÉ LIVE DÁTA</span>
            </div>
            <div class="panel market-chart-panel">
                <div class="market-chart-head">
                    <div class="market-chart-title">
                        <span>TRHOVÝ GRAF</span>
                        <span id="market-chart-state" class="tag tag-muted">NAČÍTAVAM</span>
                        <span id="market-chart-range-info" class="tag tag-muted">LIVE POHĽAD</span>
                    </div>
                    <div class="market-controls">
                        <select id="market-symbol-select" aria-label="Rýchly výber tokenu">
                            {% for sym in TOP_LIQUID_SYMBOLS %}
                            <option value="{{ sym }}" {% if sym == 'SOL-USDC' %}selected{% endif %}>{{ sym }}</option>
                            {% endfor %}
                        </select>
                        <input id="market-symbol" value="SOL-USDC" aria-label="Obchodný pár" maxlength="24" spellcheck="false" placeholder="SOL-USDC">
                        <select id="market-timeframe" aria-label="Časový interval">
                            <option value="3m">3m</option><option value="5m">5m</option><option value="8m">8m</option>
                            <option value="10m">10m</option><option value="15m" selected>15m</option><option value="20m">20m</option>
                            <option value="30m">30m</option><option value="45m">45m</option><option value="1h">1h</option>
                            <option value="2h">2h</option><option value="4h">4h</option>
                        </select>
                        <button class="btn btn-sm" type="button" onclick="syncChartWithApexTf()" title="Nastaviť rovnaký TF ako v Apexe">SYNCHRO S APEXOM</button>
                        <button class="btn btn-sm" type="button" onclick="loadMarketChart(true)">OBNOVIŤ</button>
                    </div>
                </div>
                <div class="market-tf-bar">
                    <div class="market-tf-buttons">
                        <span class="ribbon-label">GRAF TF</span>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="3m" onclick="setMarketChartTf('3m')">3M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="5m" onclick="setMarketChartTf('5m')">5M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="8m" onclick="setMarketChartTf('8m')">8M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="10m" onclick="setMarketChartTf('10m')">10M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="15m" onclick="setMarketChartTf('15m')">15M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="20m" onclick="setMarketChartTf('20m')">20M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="30m" onclick="setMarketChartTf('30m')">30M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="45m" onclick="setMarketChartTf('45m')">45M</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="1h" onclick="setMarketChartTf('1h')">1H</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="2h" onclick="setMarketChartTf('2h')">2H</button>
                        <button type="button" class="chart-tf-btn btn btn-sm" data-chart-tf="4h" onclick="setMarketChartTf('4h')">4H</button>
                    </div>
                    <div class="chart-nav-actions">
                        <button type="button" class="btn btn-sm" onclick="panMarketChart(-20)" title="Posunúť do histórie">◀ DOZADU</button>
                        <button type="button" class="btn btn-sm" onclick="panMarketChart(20)" title="Posunúť dopredu">DOPREDU ▶</button>
                        <button type="button" id="measure-toggle-btn" class="btn btn-sm" onclick="toggleMeasureTool()" title="Percentuálne meranie medzi dvoma bodmi (alebo Shift + klik)">MERANIE %</button>
                        <button type="button" class="btn btn-sm" id="measure-clear-btn" style="display:none;" onclick="clearMeasureTool()" title="Zrušiť aktívne meranie">ZRUŠIŤ MERANIE</button>
                        <button type="button" class="btn btn-sm" onclick="zoomMarketChart(0.8)" title="Priblížiť sviečky">ZOOM +</button>
                        <button type="button" class="btn btn-sm" onclick="zoomMarketChart(1.25)" title="Oddialiť sviečky">ZOOM -</button>
                        <button type="button" class="btn btn-sm" onclick="centerMarketChartView()" title="Posunúť poslednú sviečku do stredu okna">STREDU</button>
                        <button type="button" class="btn btn-sm btn-orange" onclick="resetMarketChartView()" title="Návrat na aktuálnu sviečku">LIVE KONIEC ⇥</button>
                    </div>
                </div>
                <div class="market-measure-banner" id="market-measure-banner">
                    <span id="market-measure-summary">Meranie aktívne: klikni na počiatočný bod a potom na koncový bod (alebo použi Shift + klik).</span>
                    <button type="button" class="btn btn-sm" onclick="clearMeasureTool()">VYČISTIŤ</button>
                </div>
                <div class="market-quote-row">
                    <div><div class="kpi-label" id="market-symbol-label">SOL-USDC</div><div class="market-last" id="market-last-price">--</div></div>
                    <div class="market-meta"><span>24H: <b id="market-change">--</b></span><span>OBJEM: <b id="market-volume">--</b></span><span>POSLEDNÁ AKTUALIZÁCIA: <b id="market-updated">--</b></span></div>
                </div>
                <div class="market-tv-box" id="market-tv-box">
                    <div class="market-chart-wrap" id="market-chart-wrap">
                        <div class="market-tv-overlay-top">
                            <div class="market-tv-overlay-row">
                                <span class="market-tv-overlay-title" id="tv-overlay-symbol">SOL/USDC · OKX</span>
                                <span id="tv-overlay-ohlc" style="color:#9598A1;">O -- H -- L -- C --</span>
                            </div>
                            <div class="market-tv-overlay-row">
                                <span class="market-tv-overlay-title" id="tv-overlay-hma-title">Trend MA Pro (Bullish / Bearish) HMA 65</span>
                                <span class="market-tv-overlay-val" id="tv-overlay-hma-val" style="color:#26C6DA;">--</span>
                            </div>
                        </div>
                        <button type="button" id="market-jump-live-btn" class="btn btn-orange market-jump-live-btn" onclick="resetMarketChartView()">NA KONIEC (LIVE) ⇥</button>
                        <canvas id="market-chart" aria-label="OHLC sviečkový graf OKX s HMA a značkami obchodov"></canvas>
                    </div>
                    <div class="market-rsi-head"><strong>RSI <span id="market-rsi-period">14</span></strong><span id="market-rsi-value">--</span><span class="market-rsi-legend">BUY1 / BUY2 / BUY3 · SELL</span></div>
                    <div class="market-rsi-wrap" id="market-rsi-wrap">
                        <div class="market-tv-overlay-rsi">
                            <span class="market-tv-overlay-title" id="tv-overlay-rsi-title">RSI + 3 Buy Levels (14)</span>
                            <span id="tv-overlay-rsi-levels" style="color:#B2B5BE;">30 · 40 · 50 · SELL 60</span>
                            <span id="market-rsi-value">--</span>
                        </div>
                        <canvas id="market-rsi-chart" aria-label="RSI panel s úrovňami BUY1 BUY2 BUY3 a SELL"></canvas>
                    </div>
                </div>
                <div class="market-chart-legend"><span><i class="candle-tv-swatch"></i>Sviečky (TV štýl)</span><span><i class="legend-line green-legend"></i><b id="market-hma-label">HMA 65</b> Bullish</span><span><i class="legend-line red-legend"></i>Bearish</span><span>▲ BUY / ▼ SELL = vykonané obchody</span></div>
                <div class="market-chart-foot"><span>Ovládanie: ťahanie = posun (aj do stredu okna) · koliesko = zoom · MERANIE % alebo Shift+klik = % meranie · dvojklik = návrat na Live</span><span>Len zobrazovacie dáta – stratégia a exekúcia zostávajú nezmenené.</span></div>
            </div>
        </section>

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
                            <input type="checkbox" id="s-hma-buy1-enabled" {% if SETTINGS.hma_buy1_filter_enabled %}checked{% endif %}>
                            <b>1. BUY Trend</b>
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-hma-buy2-enabled" {% if SETTINGS.hma_buy2_filter_enabled %}checked{% endif %}>
                            <b>2. BUY Trend</b>
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-hma-buy3-enabled" {% if SETTINGS.hma_buy3_filter_enabled %}checked{% endif %}>
                            <b>3. BUY Trend</b>
                        </label>
                        <label class="field">
                            Ciara:
                            <select id="s-hma-type" class="select-ctl">
                                <option value="HMA" {% if SETTINGS.hma_filter_type == 'HMA' %}selected{% endif %}>HMA</option>
                                <option value="EMA" {% if SETTINGS.hma_filter_type == 'EMA' %}selected{% endif %}>EMA</option>
                                <option value="SMA" {% if SETTINGS.hma_filter_type == 'SMA' %}selected{% endif %}>SMA</option>
                                <option value="WMA" {% if SETTINGS.hma_filter_type == 'WMA' %}selected{% endif %}>WMA</option>
                                <option value="TMA" {% if SETTINGS.hma_filter_type == 'TMA' %}selected{% endif %}>TMA</option>
                                <option value="RMA" {% if SETTINGS.hma_filter_type == 'RMA' %}selected{% endif %}>RMA</option>
                            </select>
                        </label>
                        <label class="field">
                            Dlzka ciary:
                            <input type="number" id="s-hma-len" class="input-num" min="2" max="500" value="{{ SETTINGS.hma_filter_len }}">
                        </label>
                        <label class="field">
                            <input type="checkbox" id="s-hma-price-pos" {% if SETTINGS.hma_filter_require_price_pos %}checked{% endif %}>
                            Cena nad ciarou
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
                            <input type="checkbox" id="s-rsi-smooth-enabled" {% if SETTINGS.rsi_smooth_enabled %}checked{% endif %}>
                            <b>Vyhladit RSI</b>
                        </label>
                        <label class="field">
                            Typ vyhladenia:
                            <select id="s-rsi-smooth-type" class="select-ctl">
                                <option value="EMA" {% if SETTINGS.rsi_smooth_type == 'EMA' %}selected{% endif %}>EMA</option>
                                <option value="RMA" {% if SETTINGS.rsi_smooth_type == 'RMA' %}selected{% endif %}>RMA</option>
                                <option value="SMA" {% if SETTINGS.rsi_smooth_type == 'SMA' %}selected{% endif %}>SMA</option>
                            </select>
                        </label>
                        <label class="field">
                            Dlzka vyhladenia:
                            <input type="number" id="s-rsi-smooth-len" class="input-num" min="1" max="30" value="{{ SETTINGS.rsi_smooth_len }}">
                        </label>
                    </div>
                </div>

                <div class="settings-row">
                    <div class="settings-cat">02 / SL, 1% LOCK &amp; TTP</div>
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
                            <input type="number" id="s-fee-pct" class="input-num" step="0.01" value="{{ SETTINGS.taker_fee_pct }}">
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
        </main>
    </div>
    <div class="toast-container" id="toast-container"></div>

    <script>
        let activeTfUi = "{{ CURRENT_TIMEFRAME|upper }}";
        let activeParallelUi = {{ SETTINGS.max_parallel|int }};
        let activeBudgetUi = {{ SETTINGS.max_budget_cap|int }};
        let activeCandleTypeUi = "{{ SETTINGS.candle_type|default('normal') }}";

        function applySavedTheme() {
            const saved = localStorage.getItem("apex_swiss_theme") || "dark";
            const btn = document.getElementById("theme-btn");
            document.documentElement.setAttribute("data-theme", saved);
            btn.textContent = saved === "dark" ? "REŽIM: TMAVÝ" : "REŽIM: SVETLÝ";
        }

        function toggleTheme() {
            const isDark = document.documentElement.getAttribute("data-theme") !== "light";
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
                setMarketChartTf(activeTfUi.toLowerCase(), true);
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
                hma_buy1_filter_enabled: document.getElementById("s-hma-buy1-enabled").checked,
                hma_buy2_filter_enabled: document.getElementById("s-hma-buy2-enabled").checked,
                hma_buy3_filter_enabled: document.getElementById("s-hma-buy3-enabled").checked,
                hma_filter_type: document.getElementById("s-hma-type").value,
                hma_filter_len: parseInt(document.getElementById("s-hma-len").value, 10),
                hma_filter_require_price_pos: document.getElementById("s-hma-price-pos").checked,
                rsi_sell_level: parseFloat(document.getElementById("s-rsi-sell").value),
                rsi_only_confirmed: document.getElementById("s-rsi-conf").checked,
                rsi_sell_exit_enabled: document.getElementById("s-rsi-sell-exit").checked,
                require_fresh_buy_after_exit: document.getElementById("s-fresh-buy-after-exit").checked,
                rsi_smooth_enabled: document.getElementById("s-rsi-smooth-enabled").checked,
                rsi_smooth_type: document.getElementById("s-rsi-smooth-type").value,
                rsi_smooth_len: parseInt(document.getElementById("s-rsi-smooth-len").value, 10),
                operator_notes: document.getElementById("s-operator-notes").value,
                sl_enabled: document.getElementById("s-sl-enabled").checked,
                sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                candle_sl_enabled: document.getElementById("s-candle-sl-enabled").checked,
                candle_sl_lookback: parseInt(document.getElementById("s-candle-sl-lookback").value, 10),
                ttp_enabled: document.getElementById("s-ttp-enabled").checked,
                ttp_lock_pct: parseFloat(document.getElementById("s-ttp-lock").value),
                ttp_trail_pct: parseFloat(document.getElementById("s-ttp-trail").value),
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
                showToast("Vsetky nastavenia ulozene (" + (activeCandleTypeUi === "heikin_ashi" ? "Heikin-Ashi" : "Normálne") + ").");
                refreshStatus();
                loadMarketChart(true);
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

        // LIVE OKX chart is display-only. It does not feed or alter the strategy engine.
        // Supports TradingView-like horizontal panning (including into middle/right margin), wheel zooming,
        // crosshair hover, timeframe switching & percentage measurement (/measure/).
        let marketChartRows = [];
        let marketChartIndicators = {};
        let marketChartMarkers = [];
        let marketChartBusy = false;
        let marketChartTimer = null;
        let marketChartResizeObserver = null;

        let chartVisibleCount = 115;
        // chartRightOffset can be negative (up to ~45% of visible bars) so the last candle can sit near the middle of the window like TradingView.
        let chartRightOffset = 0;
        let chartCrosshair = null; // { x, y, pane: 'price' | 'rsi', index }
        let chartDragState = null;

        // Percentage / Measure tool state (TradingView /measure/ style)
        let measureModeActive = false;
        let measureStart = null; // { globalIndex, price, time, xRatio }
        let measureEnd = null;   // { globalIndex, price, time, xRatio }
        let measureLocked = false;

        function getRightMarginLimit() {
            return -Math.max(10, Math.round(chartVisibleCount * 0.45));
        }

        function syncMeasureUi() {
            const btn = document.getElementById("measure-toggle-btn");
            const clrBtn = document.getElementById("measure-clear-btn");
            const banner = document.getElementById("market-measure-banner");
            const summaryEl = document.getElementById("market-measure-summary");
            const priceWrap = document.getElementById("market-chart-wrap");
            const rsiWrap = document.getElementById("market-rsi-wrap");

            if (btn) btn.classList.toggle("btn-orange", measureModeActive);
            const hasMeasure = Boolean(measureStart && measureEnd);
            if (clrBtn) clrBtn.style.display = (measureModeActive || measureStart || hasMeasure) ? "inline-flex" : "none";
            if (priceWrap) priceWrap.classList.toggle("measuring", measureModeActive);
            if (rsiWrap) rsiWrap.classList.toggle("measuring", measureModeActive);

            if (!banner || !summaryEl) return;
            if (!measureModeActive && !measureStart && !hasMeasure) {
                banner.classList.remove("active");
                return;
            }
            banner.classList.add("active");
            if (measureStart && !hasMeasure) {
                summaryEl.textContent = "Štart: " + formatMarketNumber(measureStart.price) + " · klikni na koncový bod pre zobrazenie % zmeny a počtu sviečok.";
                return;
            }
            if (hasMeasure) {
                const p1 = measureStart.price;
                const p2 = measureEnd.price;
                const diffPrice = p2 - p1;
                const pctChange = p1 !== 0 ? (diffPrice / p1) * 100.0 : 0.0;
                const barsDiff = Math.abs(measureEnd.globalIndex - measureStart.globalIndex);
                const dirSign = pctChange >= 0 ? "+" : "";
                const lockTxt = measureLocked ? " [UZAMKNUTÉ]" : " [NÁHĽAD]";
                summaryEl.textContent =
                    "Meranie" + lockTxt + ": " + dirSign + pctChange.toFixed(2) + "% (" +
                    (diffPrice >= 0 ? "+" : "") + formatMarketNumber(diffPrice) + ") · " +
                    barsDiff + " sviečok · " + formatMarketNumber(p1) + " → " + formatMarketNumber(p2);
            }
        }

        function toggleMeasureTool() {
            measureModeActive = !measureModeActive;
            if (!measureModeActive && !measureLocked) {
                measureStart = null;
                measureEnd = null;
            } else if (measureModeActive) {
                measureStart = null;
                measureEnd = null;
                measureLocked = false;
            }
            syncMeasureUi();
            drawMarketChart();
        }

        function clearMeasureTool() {
            measureModeActive = false;
            measureStart = null;
            measureEnd = null;
            measureLocked = false;
            syncMeasureUi();
            drawMarketChart();
        }

        function syncMarketChartTfButtons() {
            const tfVal = (document.getElementById("market-timeframe")?.value || "15m").toLowerCase();
            document.querySelectorAll(".chart-tf-btn").forEach((btn) => {
                const b = (btn.getAttribute("data-chart-tf") || "").toLowerCase();
                btn.classList.toggle("btn-orange", b === tfVal);
            });
        }

        function setMarketChartTf(tf, silent) {
            const tfEl = document.getElementById("market-timeframe");
            if (!tfEl) return;
            const norm = String(tf || "15m").toLowerCase().trim();
            if ([...tfEl.options].some(o => o.value === norm)) {
                tfEl.value = norm;
            }
            chartRightOffset = 0;
            chartCrosshair = null;
            syncMarketChartTfButtons();
            loadMarketChart(!silent);
        }

        function syncChartWithApexTf() {
            const apexTf = String(activeTfUi || "15M").toLowerCase();
            setMarketChartTf(apexTf, false);
            showToast("Graf synchronizovaný na TF: " + apexTf.toUpperCase());
        }

        function selectMarketSymbol(sym, resetOffset = true) {
            const clean = String(sym || "").trim().toUpperCase();
            if (!clean) return;
            const inp = document.getElementById("market-symbol");
            const sel = document.getElementById("market-symbol-select");
            if (inp) inp.value = clean;
            if (sel && [...sel.options].some(o => o.value === clean)) {
                sel.value = clean;
            }
            if (resetOffset) {
                chartRightOffset = 0;
                chartCrosshair = null;
            }
            loadMarketChart(true);
        }

        function clampChartViewport() {
            const total = marketChartRows.length;
            if (total <= 0) {
                chartRightOffset = 0;
                return;
            }
            const minBars = 25;
            const maxBars = Math.max(minBars, Math.min(300, total));
            chartVisibleCount = Math.max(minBars, Math.min(maxBars, Math.round(chartVisibleCount)));
            const minOffset = getRightMarginLimit();
            const maxOffset = Math.max(minOffset, total - chartVisibleCount);
            chartRightOffset = Math.max(minOffset, Math.min(maxOffset, Math.round(chartRightOffset)));
        }

        function panMarketChart(deltaBars) {
            if (!marketChartRows.length) return;
            chartRightOffset -= deltaBars;
            clampChartViewport();
            drawMarketChart();
        }

        function zoomMarketChart(factor, anchorRatio = 0.5) {
            if (!marketChartRows.length) return;
            const total = marketChartRows.length;
            const oldCount = Math.min(total, chartVisibleCount);
            const oldEnd = Math.min(total, Math.max(0, total - chartRightOffset));
            const oldStart = Math.max(0, oldEnd - oldCount);
            const anchorIndex = oldStart + anchorRatio * oldCount;

            chartVisibleCount = Math.round(oldCount * factor);
            clampChartViewport();

            const newCount = Math.min(total, chartVisibleCount);
            const newStart = Math.round(anchorIndex - anchorRatio * newCount);
            const newEnd = newStart + newCount;
            chartRightOffset = total - newEnd;
            clampChartViewport();
            drawMarketChart();
        }

        function centerMarketChartView() {
            if (!marketChartRows.length) return;
            chartRightOffset = getRightMarginLimit();
            clampChartViewport();
            drawMarketChart();
        }

        function resetMarketChartView() {
            chartRightOffset = 0;
            chartCrosshair = null;
            clampChartViewport();
            drawMarketChart();
        }

        function marketChartStatus(text, ok) {
            const el = document.getElementById("market-chart-state");
            if (!el) return;
            el.textContent = text;
            el.className = "tag " + (ok ? "tag-green" : "tag-muted");
        }

        function formatMarketNumber(v) {
            const n = Number(v);
            if (!Number.isFinite(n)) return "--";
            return n >= 1000 ? n.toLocaleString("en-US", {maximumFractionDigits:2}) : n.toLocaleString("en-US", {maximumFractionDigits:8});
        }

        function formatCandleTimestamp(tsSec, barTf) {
            const dt = new Date(Number(tsSec) * 1000);
            if (Number.isNaN(dt.getTime())) return "--";
            const tf = String(barTf || "15m").toLowerCase();
            if (tf === "1h" || tf === "2h" || tf === "4h") {
                return dt.toLocaleDateString([], { day: "2-digit", month: "2-digit" }) + " " +
                    dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
            }
            return dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        }

        function drawTvPriceTag(ctx, xRight, yPos, textStr, bgColor, fgColor) {
            const padX = 5;
            const boxH = 16;
            const boxW = xRight - 2;
            ctx.fillStyle = bgColor;
            ctx.fillRect(2, yPos - boxH / 2, boxW, boxH);
            ctx.fillStyle = fgColor || "#FFFFFF";
            ctx.font = "bold 10px monospace";
            ctx.textAlign = "right";
            ctx.fillText(textStr, xRight - padX, yPos + 3.5);
        }

        function updateChartNavigationBadge(startIdx, endIdx, total) {
            const infoEl = document.getElementById("market-chart-range-info");
            const jumpBtn = document.getElementById("market-jump-live-btn");
            if (infoEl) {
                if (!total) {
                    infoEl.textContent = "BEZ DÁT";
                    infoEl.className = "tag tag-muted";
                } else if (chartRightOffset > 0) {
                    infoEl.textContent = "HISTÓRIA (-" + chartRightOffset + " sv.) · " + (endIdx - startIdx) + "/" + total;
                    infoEl.className = "tag tag-orange";
                } else if (chartRightOffset < 0) {
                    infoEl.textContent = "STREDU / VOĽNÝ OKRAJ (+" + Math.abs(chartRightOffset) + " sv.)";
                    infoEl.className = "tag tag-green";
                } else {
                    infoEl.textContent = "LIVE KONIEC · " + (endIdx - startIdx) + "/" + total + " sv.";
                    infoEl.className = "tag tag-muted";
                }
            }
            if (jumpBtn) {
                jumpBtn.classList.toggle("visible", chartRightOffset !== 0);
            }
        }

        function drawMarketChart() {
            const canvas = document.getElementById("market-chart");
            const rsiCanvas = document.getElementById("market-rsi-chart");
            if (!canvas || !rsiCanvas) return;
            clampChartViewport();

            const total = marketChartRows.length;
            const endIdx = Math.min(total, Math.max(0, total - chartRightOffset));
            const startIdx = Math.max(0, endIdx - chartVisibleCount);
            const rows = marketChartRows.slice(startIdx, endIdx);
            updateChartNavigationBadge(startIdx, endIdx, total);

            const dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
            const tvBg = "#131722";
            const tvGrid = "#1E222D";
            const tvAxisText = "#868993";
            const tvAxisBorder = "#2A2E39";
            const setup = (el, minH) => {
                const rect = el.getBoundingClientRect();
                const w = Math.max(320, Math.floor(rect.width));
                const h = Math.max(minH, Math.floor(rect.height));
                el.width = Math.floor(w * dpr); el.height = Math.floor(h * dpr);
                const c = el.getContext("2d"); c.setTransform(dpr,0,0,dpr,0,0);
                c.clearRect(0,0,w,h); c.fillStyle = tvBg; c.fillRect(0,0,w,h);
                return {c,w,h};
            };
            const price = setup(canvas, 300);
            const rsi = setup(rsiCanvas, 165);
            const ctx = price.c, rctx = rsi.c;
            if (!rows.length) {
                ctx.fillStyle = tvAxisText; ctx.font = "12px monospace"; ctx.textAlign = "center";
                ctx.fillText("Čakám na trhové dáta OKX…", price.w / 2, price.h / 2); return;
            }
            const left = 10, right = 74, top = 46, bottom = 10, plotW = price.w - left - right;
            const plotH = price.h - top - bottom;
            const lows = rows.map(x => x.low), highs = rows.map(x => x.high);
            const hmaAll = marketChartIndicators.hma || [];
            const hma = hmaAll.slice(startIdx, endIdx);
            const validHma = hma.filter(v => Number.isFinite(v));
            const lo = Math.min(...lows, ...validHma), hi = Math.max(...highs, ...validHma);
            const pad = (hi - lo || hi * 0.01 || 1) * 0.08, minP = lo - pad, maxP = hi + pad;
            const y = v => top + (maxP - v) / (maxP - minP) * plotH;
            // Fixed bar width based on chartVisibleCount so dragging into negative rightOffset keeps natural candle spacing
            const barSpanCount = Math.max(1, chartVisibleCount);
            const step = plotW / barSpanCount, bodyW = Math.max(2.0, Math.min(12.0, step * 0.62));
            const candleX = i => left + i * step + step / 2;

            // TradingView grid + right price axis separator
            ctx.font = "10px monospace";
            ctx.textAlign = "right";
            ctx.strokeStyle = tvGrid;
            ctx.fillStyle = tvAxisText;
            ctx.lineWidth = 1;
            const gridSteps = 5;
            for (let i = 0; i <= gridSteps; i++) {
                const yy = top + i * plotH / gridSteps;
                ctx.beginPath(); ctx.moveTo(left, yy); ctx.lineTo(price.w - right, yy); ctx.stroke();
                ctx.fillText(formatMarketNumber(maxP - i * (maxP - minP) / gridSteps), price.w - 7, yy + 3);
            }
            ctx.strokeStyle = tvAxisBorder;
            ctx.beginPath(); ctx.moveTo(price.w - right, 0); ctx.lineTo(price.w - right, price.h); ctx.stroke();

            // TradingView-style candles
            rows.forEach((c, i) => {
                const x = candleX(i);
                const up = c.close >= c.open;
                const wickColor = "#E68A2E";
                const bodyFill = up ? "#F4F6F9" : "#D4DBE4";
                ctx.strokeStyle = wickColor;
                ctx.lineWidth = 1.1;
                ctx.beginPath();
                ctx.moveTo(x, y(c.high));
                ctx.lineTo(x, y(c.low));
                ctx.stroke();

                const yo = y(Math.max(c.open, c.close));
                const yc = y(Math.min(c.open, c.close));
                const bh = Math.max(1.5, yc - yo);
                ctx.fillStyle = bodyFill;
                ctx.fillRect(x - bodyW / 2, yo, bodyW, bh);
                ctx.strokeRect(x - bodyW / 2, yo, bodyW, bh);
            });

            // Trend MA Pro (HMA): cyan/turquoise when rising (bullish), coral-red when falling (bearish)
            for (let i = 1; i < rows.length; i++) {
                const a = hma[i - 1], b = hma[i];
                if (!Number.isFinite(a) || !Number.isFinite(b)) continue;
                ctx.strokeStyle = b >= a ? "#26C6DA" : "#F23645";
                ctx.lineWidth = 2.2;
                ctx.beginPath();
                ctx.moveTo(candleX(i - 1), y(a));
                ctx.lineTo(candleX(i), y(b));
                ctx.stroke();
            }

            // Dotted horizontal last price line + right axis tags (HMA + Last Close of latest candle)
            const latestLiveCandle = marketChartRows[marketChartRows.length - 1];
            const lastVisibleCandle = rows[rows.length - 1];
            const latestClose = Number(latestLiveCandle.close);
            const lastVisibleHma = validHma.length ? validHma[validHma.length - 1] : null;
            const prevVisibleHma = validHma.length > 1 ? validHma[validHma.length - 2] : lastVisibleHma;
            const hmaBull = lastVisibleHma !== null && prevVisibleHma !== null ? lastVisibleHma >= prevVisibleHma : true;

            if (Number.isFinite(latestClose) && latestClose >= minP && latestClose <= maxP) {
                const yLast = y(latestClose);
                ctx.save();
                ctx.strokeStyle = "#E68A2E";
                ctx.setLineDash([2, 2]);
                ctx.beginPath();
                ctx.moveTo(left, yLast);
                ctx.lineTo(price.w - right, yLast);
                ctx.stroke();
                ctx.restore();
            }

            ctx.save();
            ctx.translate(price.w - right, 0);
            if (lastVisibleHma !== null && Number.isFinite(lastVisibleHma)) {
                drawTvPriceTag(ctx, right, y(lastVisibleHma), formatMarketNumber(lastVisibleHma), hmaBull ? "#1B7F8E" : "#C93B2B", "#FFFFFF");
            }
            if (Number.isFinite(latestClose) && latestClose >= minP && latestClose <= maxP) {
                drawTvPriceTag(ctx, right, y(latestClose), formatMarketNumber(latestClose), "#D97724", "#FFFFFF");
            }
            ctx.restore();

            // Executed bot trade markers mapped to nearest visible candle
            marketChartMarkers.forEach(m => {
                const mTime = Number(m.time);
                if (!Number.isFinite(mTime) || !rows.length) return;
                if (mTime < rows[0].time - 86400 || mTime > rows[rows.length - 1].time + 86400) return;
                let bestIdx = -1;
                let bestDiff = Infinity;
                for (let i = 0; i < rows.length; i++) {
                    const diff = Math.abs(Number(rows[i].time) - mTime);
                    if (diff < bestDiff) {
                        bestDiff = diff;
                        bestIdx = i;
                    }
                }
                const barSpan = rows.length > 1 ? Math.abs(Number(rows[1].time) - Number(rows[0].time)) : 900;
                if (bestIdx < 0 || bestDiff > barSpan * 1.5) return;
                const c = rows[bestIdx], x = candleX(bestIdx), isBuy = m.side === "BUY";
                const yy = isBuy ? y(c.low) + 10 : y(c.high) - 10;
                ctx.fillStyle = isBuy ? "#26C6DA" : "#F23645"; ctx.beginPath();
                ctx.moveTo(x, yy + (isBuy ? 7 : -7)); ctx.lineTo(x - 6, yy + (isBuy ? -5 : 5)); ctx.lineTo(x + 6, yy + (isBuy ? -5 : 5)); ctx.closePath(); ctx.fill();
            });

            // Hover candle selection for TradingView crosshair + top-left OHLC readout
            const hoverIdx = (chartCrosshair && Number.isInteger(chartCrosshair.index) && chartCrosshair.index >= 0 && chartCrosshair.index < rows.length)
                ? chartCrosshair.index
                : (rows.length - 1);
            const focusCandle = rows[hoverIdx] || lastVisibleCandle;
            const focusHma = Number.isFinite(hma[hoverIdx]) ? hma[hoverIdx] : lastVisibleHma;
            const focusPrevHma = (hoverIdx > 0 && Number.isFinite(hma[hoverIdx - 1])) ? hma[hoverIdx - 1] : focusHma;
            const focusHmaBull = focusHma !== null && focusPrevHma !== null ? focusHma >= focusPrevHma : hmaBull;

            // Update TradingView top-left overlay text
            const symTxt = (document.getElementById("market-symbol").value || "SOL-USDC").toUpperCase().replace("-", "/");
            const tfTxt = (document.getElementById("market-timeframe").value || "15m").toUpperCase();
            document.getElementById("tv-overlay-symbol").textContent = symTxt + " · " + tfTxt + " · OKX";
            document.getElementById("tv-overlay-ohlc").textContent =
                "O " + formatMarketNumber(focusCandle.open) +
                "  H " + formatMarketNumber(focusCandle.high) +
                "  L " + formatMarketNumber(focusCandle.low) +
                "  C " + formatMarketNumber(focusCandle.close);
            const hmaName = (marketChartIndicators.hma_type || "HMA") + " " + (marketChartIndicators.hma_len || 65);
            document.getElementById("tv-overlay-hma-title").textContent = "Trend MA Pro (Bullish / Bearish) " + hmaName;
            const hmaValEl = document.getElementById("tv-overlay-hma-val");
            hmaValEl.textContent = focusHma !== null ? formatMarketNumber(focusHma) : "--";
            hmaValEl.style.color = focusHmaBull ? "#26C6DA" : "#F23645";

            // ================= PERCENTAGE MEASURE OVERLAY (/measure/) =================
            if (measureStart && measureEnd) {
                const x1 = left + measureStart.xRatio * plotW;
                const x2 = left + measureEnd.xRatio * plotW;
                const y1 = y(measureStart.price);
                const y2 = y(measureEnd.price);
                const diffPrice = measureEnd.price - measureStart.price;
                const pctChange = measureStart.price !== 0 ? (diffPrice / measureStart.price) * 100.0 : 0.0;
                const barsDiff = Math.abs(measureEnd.globalIndex - measureStart.globalIndex);
                const isPos = pctChange >= 0;

                const boxLeft = Math.max(left, Math.min(x1, x2));
                const boxRight = Math.min(price.w - right, Math.max(x1, x2));
                const boxTop = Math.min(y1, y2);
                const boxHeight = Math.max(2, Math.abs(y2 - y1));

                ctx.save();
                ctx.fillStyle = isPos ? "rgba(38, 198, 218, 0.14)" : "rgba(242, 54, 69, 0.14)";
                ctx.strokeStyle = isPos ? "#26C6DA" : "#F23645";
                ctx.lineWidth = 1.4;
                ctx.setLineDash([4, 3]);
                ctx.fillRect(boxLeft, boxTop, Math.max(2, boxRight - boxLeft), boxHeight);
                ctx.strokeRect(boxLeft, boxTop, Math.max(2, boxRight - boxLeft), boxHeight);

                // Start & end anchor dots
                ctx.setLineDash([]);
                ctx.fillStyle = isPos ? "#26C6DA" : "#F23645";
                ctx.beginPath(); ctx.arc(x1, y1, 4, 0, Math.PI * 2); ctx.fill();
                ctx.beginPath(); ctx.arc(x2, y2, 4, 0, Math.PI * 2); ctx.fill();

                // Measure summary pill
                const labelLines = [
                    (isPos ? "+" : "") + pctChange.toFixed(2) + "% (" + (diffPrice >= 0 ? "+" : "") + formatMarketNumber(diffPrice) + ")",
                    barsDiff + " sviečok"
                ];
                ctx.font = "bold 11px monospace";
                const pillW = Math.max(130, Math.max(...labelLines.map(s => ctx.measureText(s).width)) + 18);
                const pillH = 34;
                let pillX = (boxLeft + boxRight) / 2 - pillW / 2;
                pillX = Math.max(left + 4, Math.min(price.w - right - pillW - 4, pillX));
                let pillY = isPos ? (boxTop - pillH - 8) : (boxTop + boxHeight + 8);
                if (pillY < top + 4) pillY = boxTop + 6;
                if (pillY + pillH > price.h - bottom - 4) pillY = price.h - bottom - pillH - 4;

                ctx.fillStyle = isPos ? "#12323A" : "#3B1820";
                ctx.fillRect(pillX, pillY, pillW, pillH);
                ctx.strokeStyle = isPos ? "#26C6DA" : "#F23645";
                ctx.lineWidth = 1.2;
                ctx.strokeRect(pillX, pillY, pillW, pillH);

                ctx.fillStyle = "#FFFFFF";
                ctx.textAlign = "center";
                ctx.fillText(labelLines[0], pillX + pillW / 2, pillY + 14);
                ctx.font = "10px monospace";
                ctx.fillStyle = "#D1D4DC";
                ctx.fillText(labelLines[1], pillX + pillW / 2, pillY + 28);
                ctx.restore();
            }

            // ================= RSI SUB-PANEL (TRADINGVIEW STYLE WITH COLOR BANDS & BUY1/2/3 LABELS) =================
            const rsiRows = (marketChartIndicators.rsi || []).slice(startIdx, endIdx);
            const rleft = 10, rright = 74, rtop = 24, rbottom = 22, rw = rsi.w - rleft - rright, rh = rsi.h - rtop - rbottom;
            const ry = v => rtop + (100 - v) / 100 * rh, rstep = rw / barSpanCount;
            const rsiX = i => rleft + i * rstep + rstep / 2;
            const levels = marketChartIndicators.levels || {};
            const b1 = Number(levels.buy1), b2 = Number(levels.buy2), b3 = Number(levels.buy3), sellLvl = Number(levels.sell);

            const fillBand = (vHigh, vLow, color) => {
                if (!Number.isFinite(vHigh) || !Number.isFinite(vLow)) return;
                const y1 = ry(Math.max(vHigh, vLow));
                const y2 = ry(Math.min(vHigh, vLow));
                rctx.fillStyle = color;
                rctx.fillRect(rleft, y1, rw, Math.max(1, y2 - y1));
            };
            if (Number.isFinite(b3) && Number.isFinite(b2)) fillBand(b3, b2, "rgba(217, 155, 67, 0.16)");
            if (Number.isFinite(b2) && Number.isFinite(b1)) fillBand(b2, b1, "rgba(45, 179, 152, 0.18)");
            if (Number.isFinite(b1)) fillBand(b1, 0, "rgba(156, 89, 182, 0.14)");

            // Grid + right RSI axis
            rctx.font = "10px monospace";
            rctx.textAlign = "right";
            rctx.fillStyle = tvAxisText;
            rctx.strokeStyle = tvGrid;
            rctx.lineWidth = 1;
            [0, 20, 40, 60, 80, 100].forEach(v => {
                const yy = ry(v);
                rctx.beginPath(); rctx.moveTo(rleft, yy); rctx.lineTo(rsi.w - rright, yy); rctx.stroke();
                rctx.fillText(v.toFixed(3), rsi.w - 6, yy + 3);
            });
            rctx.strokeStyle = tvAxisBorder;
            rctx.beginPath(); rctx.moveTo(rsi.w - rright, 0); rctx.lineTo(rsi.w - rright, rsi.h); rctx.stroke();

            // Horizontal level lines (BUY1, BUY2, BUY3, SELL)
            const levelRows = [
                ["BUY1", b1, "#26C6DA"],
                ["BUY2", b2, "#4DD0E1"],
                ["BUY3", b3, "#E6A23C"],
                ["SELL", sellLvl, "#F23645"]
            ];
            levelRows.forEach(([label, val, color]) => {
                if (!Number.isFinite(val)) return;
                const yy = ry(val);
                rctx.strokeStyle = color;
                rctx.lineWidth = 1.1;
                rctx.beginPath(); rctx.moveTo(rleft, yy); rctx.lineTo(rsi.w - rright, yy); rctx.stroke();
            });

            // White RSI curve
            rctx.strokeStyle = "#EAECEF";
            rctx.lineWidth = 1.7;
            rctx.beginPath();
            let begun = false;
            rsiRows.forEach((v, i) => {
                if (!Number.isFinite(v)) { begun = false; return; }
                const x = rsiX(i), yy = ry(v);
                if (!begun) { rctx.moveTo(x, yy); begun = true; } else rctx.lineTo(x, yy);
            });
            rctx.stroke();

            // BUY1 / BUY2 / BUY3 crossover markers directly on the RSI curve
            rctx.font = "bold 9px monospace";
            rctx.textAlign = "center";
            for (let i = 1; i < rsiRows.length; i++) {
                const prev = rsiRows[i - 1], curr = rsiRows[i];
                if (!Number.isFinite(prev) || !Number.isFinite(curr)) continue;
                const x = rsiX(i);
                const checks = [
                    ["BUY1", b1, "#4DD0E1"],
                    ["BUY2", b2, "#E5E9F0"],
                    ["BUY3", b3, "#F0B94D"]
                ];
                checks.forEach(([lbl, lvl, col]) => {
                    if (Number.isFinite(lvl) && prev <= lvl && curr > lvl) {
                        rctx.fillStyle = col;
                        rctx.fillText(lbl, x, Math.max(rtop + 10, ry(lvl) - 5));
                    }
                });
            }

            // Bottom time labels under RSI panel
            rctx.fillStyle = tvAxisText;
            rctx.font = "10px monospace";
            const tickCount = Math.min(6, Math.max(2, rows.length - 1));
            for (let t = 0; t <= tickCount; t++) {
                const idx = Math.min(rows.length - 1, Math.floor(t * (rows.length - 1) / tickCount));
                const x = rsiX(idx);
                const lbl = formatCandleTimestamp(rows[idx].time, tfTxt);
                rctx.textAlign = t === 0 ? "left" : (t === tickCount ? "right" : "center");
                rctx.fillText(lbl, x, rsi.h - 6);
            }

            // Highlighted current RSI tag on the right axis
            const focusRsi = Number.isFinite(rsiRows[hoverIdx])
                ? rsiRows[hoverIdx]
                : [...rsiRows].reverse().find(Number.isFinite);
            if (Number.isFinite(focusRsi)) {
                rctx.save();
                rctx.translate(rsi.w - rright, 0);
                drawTvPriceTag(rctx, rright, ry(focusRsi), focusRsi.toFixed(3), "#D8D2C5", "#131722");
                rctx.restore();
            }

            // ================= TRADINGVIEW INTERACTIVE CROSSHAIR =================
            if (chartCrosshair && hoverIdx >= 0 && hoverIdx < rows.length) {
                const cx = candleX(hoverIdx);
                const rcx = rsiX(hoverIdx);

                ctx.save();
                ctx.strokeStyle = "rgba(209, 212, 220, 0.35)";
                ctx.lineWidth = 1;
                ctx.setLineDash([4, 4]);
                ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, price.h); ctx.stroke();
                if (chartCrosshair.pane === "price" && chartCrosshair.y >= top && chartCrosshair.y <= price.h - bottom) {
                    ctx.beginPath(); ctx.moveTo(left, chartCrosshair.y); ctx.lineTo(price.w - right, chartCrosshair.y); ctx.stroke();
                    const hoverPrice = maxP - ((chartCrosshair.y - top) / plotH) * (maxP - minP);
                    ctx.setLineDash([]);
                    ctx.translate(price.w - right, 0);
                    drawTvPriceTag(ctx, right, chartCrosshair.y, formatMarketNumber(hoverPrice), "#363A45", "#FFFFFF");
                }
                ctx.restore();

                rctx.save();
                rctx.strokeStyle = "rgba(209, 212, 220, 0.35)";
                rctx.lineWidth = 1;
                rctx.setLineDash([4, 4]);
                rctx.beginPath(); rctx.moveTo(rcx, 0); rctx.lineTo(rcx, rsi.h - rbottom); rctx.stroke();
                if (chartCrosshair.pane === "rsi" && chartCrosshair.y >= rtop && chartCrosshair.y <= rsi.h - rbottom) {
                    rctx.beginPath(); rctx.moveTo(rleft, chartCrosshair.y); rctx.lineTo(rsi.w - rright, chartCrosshair.y); rctx.stroke();
                    const hoverRsiVal = 100 - ((chartCrosshair.y - rtop) / rh) * 100;
                    rctx.setLineDash([]);
                    rctx.save();
                    rctx.translate(rsi.w - rright, 0);
                    drawTvPriceTag(rctx, rright, chartCrosshair.y, hoverRsiVal.toFixed(2), "#363A45", "#FFFFFF");
                    rctx.restore();
                }
                const timeBadgeTxt = formatCandleTimestamp(focusCandle.time, tfTxt);
                rctx.setLineDash([]);
                const badgeW = 74;
                const bx = Math.max(rleft, Math.min(rsi.w - rright - badgeW, rcx - badgeW / 2));
                rctx.fillStyle = "#363A45";
                rctx.fillRect(bx, rsi.h - rbottom + 2, badgeW, rbottom - 3);
                rctx.fillStyle = "#FFFFFF";
                rctx.font = "bold 10px monospace";
                rctx.textAlign = "center";
                rctx.fillText(timeBadgeTxt, bx + badgeW / 2, rsi.h - 6);
                rctx.restore();
            }

            const rsiLenTxt = marketChartIndicators.rsi_len || 14;
            document.getElementById("market-rsi-value").textContent = Number.isFinite(focusRsi) ? focusRsi.toFixed(3) : "--";
            document.getElementById("market-rsi-period").textContent = rsiLenTxt;
            document.getElementById("tv-overlay-rsi-title").textContent = "RSI + 3 Buy Levels (" + rsiLenTxt + ")";
            const bParts = [];
            if (Number.isFinite(b1)) bParts.push("BUY1 " + b1.toFixed(0));
            if (Number.isFinite(b2)) bParts.push("BUY2 " + b2.toFixed(0));
            if (Number.isFinite(b3)) bParts.push("BUY3 " + b3.toFixed(0));
            if (Number.isFinite(sellLvl)) bParts.push("SELL " + sellLvl.toFixed(0));
            document.getElementById("tv-overlay-rsi-levels").textContent = bParts.join(" · ");
            document.getElementById("market-hma-label").textContent = hmaName;
        }

        let chartInteractionsBound = false;
        function bindMarketChartInteractions() {
            if (chartInteractionsBound) return;
            const tvBox = document.getElementById("market-tv-box");
            const priceWrap = document.getElementById("market-chart-wrap");
            const rsiWrap = document.getElementById("market-rsi-wrap");
            if (!tvBox || !priceWrap || !rsiWrap) return;
            chartInteractionsBound = true;

            const getPlotContext = (clientX, clientY, rect) => {
                const left = 10, right = 74, top = 46, bottom = 10;
                const plotW = Math.max(10, rect.width - left - right);
                const plotH = Math.max(10, rect.height - top - bottom);
                const relX = Math.max(0, Math.min(plotW, clientX - rect.left - left));
                const relY = Math.max(0, Math.min(plotH, clientY - rect.top - top));
                const xRatio = relX / plotW;

                const total = marketChartRows.length;
                const endIdx = Math.min(total, Math.max(0, total - chartRightOffset));
                const startIdx = Math.max(0, endIdx - chartVisibleCount);
                const rows = marketChartRows.slice(startIdx, endIdx);
                const hmaAll = marketChartIndicators.hma || [];
                const hma = hmaAll.slice(startIdx, endIdx);
                const lows = rows.map(x => x.low), highs = rows.map(x => x.high);
                const validHma = hma.filter(v => Number.isFinite(v));
                const lo = Math.min(...lows, ...validHma), hi = Math.max(...highs, ...validHma);
                const pad = (hi - lo || hi * 0.01 || 1) * 0.08, minP = lo - pad, maxP = hi + pad;
                const priceAtY = maxP - (relY / plotH) * (maxP - minP);

                const barSpanCount = Math.max(1, chartVisibleCount);
                const idx = Math.min(Math.max(0, rows.length - 1), Math.max(0, Math.floor(xRatio * barSpanCount)));
                const globalIndex = startIdx + idx;
                const candle = rows[idx] || marketChartRows[marketChartRows.length - 1];
                return { idx, globalIndex, xRatio, priceAtY, candle, plotW };
            };

            const onPointerDown = (e) => {
                if (e.button !== undefined && e.button !== 0) return;
                if (!marketChartRows.length) return;
                const priceRect = priceWrap.getBoundingClientRect();

                if (measureModeActive || e.shiftKey) {
                    const ctxData = getPlotContext(e.clientX, e.clientY, priceRect);
                    const pt = {
                        globalIndex: ctxData.globalIndex,
                        price: ctxData.candle ? Number(ctxData.candle.close) : ctxData.priceAtY,
                        time: ctxData.candle ? ctxData.candle.time : 0,
                        xRatio: ctxData.xRatio,
                    };
                    if (!measureStart || measureLocked) {
                        measureStart = pt;
                        measureEnd = pt;
                        measureLocked = false;
                        measureModeActive = true;
                    } else {
                        measureEnd = pt;
                        measureLocked = true;
                        measureModeActive = false;
                    }
                    syncMeasureUi();
                    drawMarketChart();
                    return;
                }

                chartDragState = {
                    startX: e.clientX,
                    startOffset: chartRightOffset,
                    plotW: Math.max(10, priceRect.width - 84),
                };
                priceWrap.classList.add("dragging");
                rsiWrap.classList.add("dragging");
            };

            const onPointerMove = (e) => {
                if (!marketChartRows.length) return;
                const priceRect = priceWrap.getBoundingClientRect();
                const rsiRect = rsiWrap.getBoundingClientRect();

                if (chartDragState) {
                    const dx = e.clientX - chartDragState.startX;
                    const pxPerBar = Math.max(1.5, chartDragState.plotW / Math.max(1, chartVisibleCount));
                    const barShift = Math.round(dx / pxPerBar);
                    chartRightOffset = chartDragState.startOffset + barShift;
                    clampChartViewport();
                    drawMarketChart();
                    return;
                }

                const inPrice = e.clientY >= priceRect.top && e.clientY <= priceRect.bottom;
                const activeRect = inPrice ? priceRect : rsiRect;
                const ctxData = getPlotContext(e.clientX, e.clientY, activeRect);
                chartCrosshair = {
                    x: e.clientX - activeRect.left,
                    y: e.clientY - activeRect.top,
                    pane: inPrice ? "price" : "rsi",
                    index: ctxData.idx,
                };

                if (measureStart && !measureLocked) {
                    measureEnd = {
                        globalIndex: ctxData.globalIndex,
                        price: ctxData.candle ? Number(ctxData.candle.close) : ctxData.priceAtY,
                        time: ctxData.candle ? ctxData.candle.time : 0,
                        xRatio: ctxData.xRatio,
                    };
                    syncMeasureUi();
                }
                drawMarketChart();
            };

            const stopDrag = () => {
                if (!chartDragState) return;
                chartDragState = null;
                priceWrap.classList.remove("dragging");
                rsiWrap.classList.remove("dragging");
            };

            tvBox.addEventListener("pointerdown", onPointerDown);
            window.addEventListener("pointermove", onPointerMove);
            window.addEventListener("pointerup", stopDrag);
            tvBox.addEventListener("pointerleave", () => {
                if (!chartDragState) {
                    chartCrosshair = null;
                    drawMarketChart();
                }
            });

            tvBox.addEventListener("wheel", (e) => {
                if (!marketChartRows.length) return;
                e.preventDefault();
                const rect = priceWrap.getBoundingClientRect();
                const { xRatio } = getPlotContext(e.clientX, e.clientY, rect);
                const zoomFactor = e.deltaY > 0 ? 1.15 : 0.87;
                zoomMarketChart(zoomFactor, xRatio);
            }, { passive: false });

            tvBox.addEventListener("dblclick", () => {
                resetMarketChartView();
            });
        }

        async function loadMarketChart(force) {
            if (marketChartBusy) return;
            const symbolEl = document.getElementById("market-symbol");
            const tfEl = document.getElementById("market-timeframe");
            const symbol = (symbolEl.value || "SOL-USDC").trim().toUpperCase();
            const bar = tfEl.value || "15m";
            syncMarketChartTfButtons();
            if (!/^[A-Z0-9]{2,15}-[A-Z0-9]{2,15}$/.test(symbol) || !symbol.endsWith("-USDC")) {
                marketChartStatus("NEPLATNÝ PÁR", false); return;
            }
            marketChartBusy = true;
            try {
                const url = "/api/market-chart?instId=" + encodeURIComponent(symbol) + "&bar=" + encodeURIComponent(bar) + "&limit=300";
                const response = await fetch(url, {cache:"no-store"});
                const data = await response.json();
                if (!response.ok || data.code !== "0") throw new Error(data.message || "OKX market data unavailable");
                marketChartRows = Array.isArray(data.candles) ? data.candles : [];
                marketChartIndicators = data.indicators || {};
                marketChartMarkers = Array.isArray(data.markers) ? data.markers : [];
                const selEl = document.getElementById("market-symbol-select");
                if (selEl && [...selEl.options].some(o => o.value === symbol)) {
                    selEl.value = symbol;
                }
                document.getElementById("market-symbol-label").textContent = symbol;
                document.getElementById("market-last-price").textContent = formatMarketNumber(data.ticker.last);
                const change = Number(data.ticker.change_pct || 0);
                const changeEl = document.getElementById("market-change");
                changeEl.textContent = (change >= 0 ? "+" : "") + change.toFixed(2) + "%";
                changeEl.className = change >= 0 ? "text-green" : "text-red";
                document.getElementById("market-volume").textContent = formatMarketNumber(data.ticker.volume_24h);
                document.getElementById("market-updated").textContent = new Date().toLocaleTimeString();
                marketChartStatus("LIVE · OKX", true);
                drawMarketChart();
            } catch (err) {
                marketChartStatus("DÁTA NEDOSTUPNÉ", false);
                if (force) showToast("Trhové dáta: " + (err.message || "chyba spojenia"));
                console.warn("market chart update failed", err);
            } finally { marketChartBusy = false; }
        }

        function startMarketChart() {
            const tf = document.getElementById("market-timeframe");
            if (tf) tf.value = String(activeTfUi || "15M").toLowerCase();
            syncMarketChartTfButtons();
            syncMeasureUi();
            const symbol = document.getElementById("market-symbol");
            const symbolSel = document.getElementById("market-symbol-select");
            if (symbol) symbol.addEventListener("keydown", e => {
                if (e.key === "Enter") {
                    chartRightOffset = 0;
                    chartCrosshair = null;
                    loadMarketChart(true);
                }
            });
            if (symbolSel) symbolSel.addEventListener("change", () => {
                selectMarketSymbol(symbolSel.value, true);
            });
            if (tf) tf.addEventListener("change", () => {
                chartRightOffset = 0;
                chartCrosshair = null;
                syncMarketChartTfButtons();
                loadMarketChart(true);
            });
            bindMarketChartInteractions();
            loadMarketChart(false);
            if (!marketChartTimer) marketChartTimer = setInterval(() => loadMarketChart(false), 3000);
            const c = document.getElementById("market-chart");
            if (c && window.ResizeObserver && !marketChartResizeObserver) {
                marketChartResizeObserver = new ResizeObserver(() => drawMarketChart());
                marketChartResizeObserver.observe(c.parentElement || c);
            }
        }

        function fmtPrice(v) {
            const n = Number(v || 0);
            if (n === 0) return "0.0000";
            return n < 0.01 ? n.toFixed(6) : n.toFixed(4);
        }

        async function refreshStatus() {
            try {
                const r = await fetch("/api/status", { cache: "no-store" });
                const d = await r.json();
                if (d.status !== "success") return;

                if (d.tf) activeTfUi = String(d.tf).toUpperCase();
                if (d.max_parallel) activeParallelUi = parseInt(d.max_parallel, 10);
                if (d.max_budget_cap) activeBudgetUi = parseInt(d.max_budget_cap, 10);
                if (d.candle_type) activeCandleTypeUi = String(d.candle_type);
                syncControlHighlights();

                const bCcy = d.balance_ccy || "USDC";
                document.getElementById("header-balance").textContent = Number(d.balance || 0).toFixed(2) + " " + bCcy;
                document.getElementById("current-stage").textContent = d.current_stage || "";
                const sideStageEl = document.getElementById("side-stage");
                if (sideStageEl) sideStageEl.textContent = d.current_stage || "";
                document.getElementById("last-update-tag").textContent = "Aktualizacia: " + (d.sk_time || "--:--:--");

                const botBtn = document.getElementById("bot-btn");
                botBtn.textContent = d.is_bot_active ? "ACTIVE" : "PAUSED";
                botBtn.className = "btn " + (d.is_bot_active ? "btn-green" : "");

                const compBtn = document.getElementById("compounding-btn");
                compBtn.textContent = "COMPOUND: " + (d.compounding_enabled ? "ON" : "OFF");
                compBtn.className = "btn " + (d.compounding_enabled ? "btn-orange" : "");

                const s = d.stats || {};
                document.getElementById("stat-winrate").textContent = Number(s.win_rate || 0).toFixed(1) + "%";
                document.getElementById("stat-trades").textContent = s.total_trades || 0;
                document.getElementById("stat-winloss").textContent = (s.wins || 0) + "W / " + (s.losses || 0) + "L";

                const netPnl = Number(s.total_pnl || 0);
                const grossPnl = Number(s.gross_pnl || 0);
                const totalFees = Number(s.total_fees || 0);
                const pnlEl = document.getElementById("stat-pnl");
                pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                pnlEl.className = "kpi-val " + (netPnl > 0 ? "text-green" : netPnl < 0 ? "text-red" : "");
                document.getElementById("stat-pnl-sub").textContent =
                    "Hruby: " + (grossPnl >= 0 ? "+" : "") + grossPnl.toFixed(2) + " $ | Poplatky: -" + totalFees.toFixed(2) + " $";

                const trades = d.active_trades || {};
                const coins = Object.keys(trades);
                document.getElementById("sell-btn").disabled = coins.length === 0;

                const tBody = document.getElementById("active-trades-body");
                if (coins.length === 0) {
                    tBody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>';
                } else {
                    tBody.innerHTML = coins.map((c) => {
                        const t = trades[c];
                        const pnlPct = Number(t.live_pnl_pct || 0);
                        const pnlUsd = Number(t.live_pnl_usdc || 0);
                        const cls = pnlUsd >= 0 ? "text-green" : "text-red";
                        const stopP = Number(t.active_stop_price || 0);
                        const stopLabel = stopP > 0
                            ? (t.ttp_active ? '<span class="text-green">TTP ' + fmtPrice(stopP) + '</span>' : '<span class="text-orange">SL ' + fmtPrice(stopP) + '</span>')
                            : '<span class="text-muted">--</span>';
                        const safeCoin = escapeHtml(c);
                        const safePair = escapeHtml(t.market_pair || c);
                        const safeBoughtAt = escapeHtml(t.bought_at || "--");
                        return "<tr>" +
                            "<td><b>" + safePair + "</b></td>" +
                            "<td>" + safeBoughtAt + "</td>" +
                            "<td>" + fmtPrice(t.entry_price) + "</td>" +
                            "<td>" + fmtPrice(t.current_price) + "</td>" +
                            "<td>" + fmtPrice(t.highest_price) + "</td>" +
                            "<td>" + stopLabel + "</td>" +
                            "<td>" + Number(t.invested_usdc || 0).toFixed(2) + " " + escapeHtml(bCcy) + "</td>" +
                            '<td class="' + cls + '">' + (pnlPct >= 0 ? "+" : "") + pnlPct.toFixed(2) + "% (" + (pnlUsd >= 0 ? "+" : "") + pnlUsd.toFixed(2) + " $)</td>" +
                            '<td><button class="btn btn-red btn-sm" onclick="sellSingleCoin(\'' + safeCoin + '\')">PREDAJ</button></td>' +
                            "</tr>";
                    }).join("");
                }

                const scanRows = d.scanner || [];
                const sBody = document.getElementById("scanner-body");
                if (scanRows.length === 0) {
                    sBody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--text-muted);padding:16px;">Cakam na data zo skenera...</td></tr>';
                } else {
                    sBody.innerHTML = scanRows.map((row) => {
                        const col = row.status_color || "muted";
                        const tagCls = col === "green" ? "tag-green" : col === "red" ? "tag-red" : col === "orange" ? "tag-orange" : "tag-muted";
                        const symStr = String(row.symbol || "");
                        const canQuickBuy = Boolean(d.is_bot_active) && !trades[symStr.split("-")[0]] && coins.length < activeParallelUi;
                        const buyBtnHtml = canQuickBuy
                            ? '<button class="btn btn-green btn-sm" style="margin-left:8px;" onclick="selectMarketSymbol(\'' + escapeHtml(symStr) + '\', true);manualBuyCustomDirect(\'' + escapeHtml(symStr.split("-")[0]) + '\')">BUY</button>'
                            : "";
                        return '<tr style="cursor:pointer;" onclick="selectMarketSymbol(\'' + escapeHtml(symStr) + '\', true)">' +
                            "<td><b>" + escapeHtml(symStr) + "</b></td>" +
                            "<td>" + fmtPrice(row.price) + "</td>" +
                            "<td>" + escapeHtml(row.signal_note || "") + "</td>" +
                            '<td onclick="event.stopPropagation();"><span class="tag ' + tagCls + '">' + escapeHtml(row.exec_signal || row.signal || "CAKAJ") + "</span>" + buyBtnHtml + "</td>" +
                            "</tr>";
                    }).join("");
                }

                const hist = d.history || [];
                const hBody = document.getElementById("history-body");
                if (hist.length === 0) {
                    hBody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete obchody.</td></tr>';
                } else {
                    hBody.innerHTML = hist.slice(0, 30).map((h) => {
                        const pnlUsd = Number(h.pnl_usdc || 0);
                        const pnlPct = Number(h.pnl_pct || 0);
                        const feeUsd = Number(h.fee_usdc || 0);
                        const cls = pnlUsd >= 0 ? "text-green" : "text-red";
                        return "<tr>" +
                            "<td>" + escapeHtml(h.time || "") + "</td>" +
                            "<td><b>" + escapeHtml(h.symbol || "") + "</b></td>" +
                            "<td>" + escapeHtml(h.reason || "") + "</td>" +
                            '<td class="' + cls + '">' + (pnlPct >= 0 ? "+" : "") + pnlPct.toFixed(2) + "% (" + (pnlUsd >= 0 ? "+" : "") + pnlUsd.toFixed(2) + " $)</td>" +
                            '<td class="text-muted">-' + feeUsd.toFixed(2) + " $</td>" +
                            "</tr>";
                    }).join("");
                }

                const logs = d.logs || [];
                const lBox = document.getElementById("logs-container");
                const count24hEl = document.getElementById("logs-24h-count");
                if (count24hEl) count24hEl.textContent = String(d.logs_24h_count ?? logs.length);
                if (logs.length === 0) {
                    lBox.innerHTML = "<div>Ziadne logy.</div>";
                } else {
                    lBox.innerHTML = logs.slice(0, 80).map((line) => "<div>" + escapeHtml(line) + "</div>").join("");
                }
            } catch (e) {}
        }

        async function manualBuyCustomDirect(coin) {
            const clean = String(coin || "").trim().toUpperCase();
            if (!clean) return;
            const js = await postApi("/api/manual-buy/" + clean);
            if (js.status === "success") { showToast("Nakup odoslany: " + js.symbol); refreshStatus(); }
            else showToast(js.message || "Chyba");
        }

        function initSidebarNav() {
            const links = Array.from(document.querySelectorAll(".side-link"));
            if (!links.length) return;
            const setActive = (href) => links.forEach(a => a.classList.toggle("active", a.getAttribute("href") === href));
            links.forEach(a => a.addEventListener("click", () => setActive(a.getAttribute("href"))));
            const sections = links.map(a => document.querySelector(a.getAttribute("href"))).filter(Boolean);
            if (!sections.length || !("IntersectionObserver" in window)) return;
            const obs = new IntersectionObserver(entries => {
                const hit = entries.filter(e => e.isIntersecting).sort((a,b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
                if (hit) setActive("#" + hit.target.id);
            }, { rootMargin: "-15% 0px -70% 0px" });
            sections.forEach(s => obs.observe(s));
        }

        applySavedTheme();
        syncControlHighlights();
        initSidebarNav();
        startMarketChart();
        refreshStatus();
        setInterval(refreshStatus, 2500);
    </script>
</body>
</html>
"""


def _compute_ma_series_for_chart(closes: list[float], ma_type: str, period: int) -> list[float | None]:
    n = len(closes)
    if n == 0:
        return []
    p = max(2, min(500, int(period)))
    mode = str(ma_type or "HMA").upper().strip()
    if mode == "SMA":
        vals = _compute_sma_float_series(closes, p)
    elif mode == "EMA":
        vals = _compute_ema_float_series(closes, p)
    elif mode == "WMA":
        vals = _compute_wma_float_series(closes, p)
    elif mode == "TMA":
        vals = _compute_tma_float_series(closes, p)
    elif mode == "RMA":
        vals = _compute_rma_float_series(closes, p)
    else:
        vals = _compute_hma_float_series(closes, p)
    warmup = min(n, p)
    return [None if i < warmup else round(float(vals[i]), 8) for i in range(n)]


def _build_chart_markers(inst_id: str) -> list[dict]:
    coin = inst_id.split("-")[0].upper()
    markers: list[dict] = []
    active = ACTIVE_TRADES.get(coin)
    if isinstance(active, dict) and active.get("market_pair") == inst_id:
        ts = int(safe_float(active.get("bought_at_ts"), 0))
        if ts > 0:
            markers.append({
                "time": ts,
                "side": "BUY",
                "price": safe_float(active.get("entry_price")),
                "label": f"BUY {coin}",
            })
    for h in CLOSED_TRADES_HISTORY[:80]:
        if h.get("symbol") != inst_id:
            continue
        e_ts = int(safe_float(h.get("entry_ts"), 0))
        x_ts = int(safe_float(h.get("exit_ts"), 0))
        if e_ts > 0:
            markers.append({
                "time": e_ts,
                "side": "BUY",
                "price": 0.0,
                "label": f"BUY {coin}",
            })
        if x_ts > 0:
            markers.append({
                "time": x_ts,
                "side": "SELL",
                "price": 0.0,
                "label": f"SELL {h.get('pnl_pct', 0):+.2f}%",
            })
    markers.sort(key=lambda m: m["time"])
    return markers


@app.get("/api/market-chart")
async def api_market_chart(instId: str = "SOL-USDC", bar: str = "15m", limit: int = 300):
    sym = str(instId or "SOL-USDC").strip().upper()
    if not re.match(r"^[A-Z0-9]{2,15}-USDC$", sym) or sym in EXCLUDED_SYMBOLS:
        return JSONResponse({"code": "400", "message": "Neplatný alebo vylúčený pár.", "candles": []}, status_code=400)
    tf = str(bar or "15m").strip().lower()
    if tf not in ALLOWED_TIMEFRAMES:
        tf = "15m"
    lim = max(30, min(300, int(limit or 300)))

    candles_res, ticker_res = await asyncio.gather(
        okx_public_request(f"/api/v5/market/candles?instId={sym}&bar={tf}&limit={lim}"),
        okx_public_request(f"/api/v5/market/ticker?instId={sym}"),
    )
    if candles_res.get("code") != "0" or not candles_res.get("data"):
        return JSONResponse(
            {"code": str(candles_res.get("code") or "502"), "message": candles_res.get("msg") or "OKX sviečky nedostupné", "candles": []},
            status_code=502,
        )

    raw_asc = list(reversed(candles_res["data"]))
    use_ha = str(SETTINGS.get("candle_type", "normal")).lower() == "heikin_ashi"
    if use_ha:
        ha_rows = compute_heikin_ashi_candles_data(raw_asc)
        candles_out = [
            {
                "time": int(safe_float(ha["ts"], 0)) // 1000,
                "open": round(ha["open"], 8),
                "high": round(ha["high"], 8),
                "low": round(ha["low"], 8),
                "close": round(ha["close"], 8),
                "volume": safe_float(raw_asc[idx][5], 0.0) if idx < len(raw_asc) else 0.0,
            }
            for idx, ha in enumerate(ha_rows)
        ]
    else:
        candles_out = [
            {
                "time": int(safe_float(c[0], 0)) // 1000,
                "open": safe_float(c[1], 0.0),
                "high": safe_float(c[2], 0.0),
                "low": safe_float(c[3], 0.0),
                "close": safe_float(c[4], 0.0),
                "volume": safe_float(c[5], 0.0),
            }
            for c in raw_asc
        ]

    closes = [c["close"] for c in candles_out]
    rsi_len = max(2, min(100, int(safe_float(SETTINGS.get("rsi_len"), 14))))
    rsi_series = _get_effective_rsi_series(closes, rsi_len)
    rsi_out = [None if v is None else round(float(v), 4) for v in rsi_series]

    hma_type = str(SETTINGS.get("hma_filter_type", "HMA")).upper().strip()
    hma_len = max(2, min(500, int(safe_float(SETTINGS.get("hma_filter_len"), 65))))
    hma_out = _compute_ma_series_for_chart(closes, hma_type, hma_len)

    t_data = (ticker_res.get("data") or [{}])[0] if ticker_res.get("code") == "0" else {}
    last_p = safe_float(t_data.get("last"), closes[-1] if closes else 0.0)
    open_24h = safe_float(t_data.get("open24h"), 0.0)
    if open_24h > 0 and last_p > 0:
        chg_pct = ((last_p - open_24h) / open_24h) * 100.0
    elif len(closes) >= 2 and closes[0] > 0:
        chg_pct = ((closes[-1] - closes[0]) / closes[0]) * 100.0
    else:
        chg_pct = 0.0

    vol_24h = safe_float(t_data.get("volCcy24h"), 0.0)

    return JSONResponse({
        "code": "0",
        "instId": sym,
        "bar": tf,
        "candle_type": "heikin_ashi" if use_ha else "normal",
        "ticker": {
            "last": last_p,
            "change_pct": round(chg_pct, 2),
            "volume_24h": vol_24h,
        },
        "candles": candles_out,
        "indicators": {
            "rsi_len": rsi_len,
            "rsi": rsi_out,
            "hma_type": hma_type,
            "hma_len": hma_len,
            "hma": hma_out,
            "levels": {
                "buy1": safe_float(SETTINGS.get("rsi_buy1_level"), 30.0) if SETTINGS.get("rsi_buy1_enabled", True) else None,
                "buy2": safe_float(SETTINGS.get("rsi_buy2_level"), 40.0) if SETTINGS.get("rsi_buy2_enabled", True) else None,
                "buy3": safe_float(SETTINGS.get("rsi_buy3_level"), 50.0) if SETTINGS.get("rsi_buy3_enabled", True) else None,
                "sell": safe_float(SETTINGS.get("rsi_sell_level"), 60.0),
            },
        },
        "markers": _build_chart_markers(sym),
    })


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    balance = await fetch_account_capital("USDC")
    stats = calculate_stats()
    _prune_old_logs()
    template = Template(HTML_TEMPLATE_CONTENT)
    html_out = template.render(
        IS_BOT_ACTIVE=IS_BOT_ACTIVE,
        CURRENT_TIMEFRAME=CURRENT_TIMEFRAME,
        CURRENT_STAGE=CURRENT_STAGE,
        BALANCE=f"{balance:.2f}",
        BALANCE_CCY=ACTIVE_BALANCE_CCY,
        SETTINGS=SETTINGS,
        TOP_LIQUID_SYMBOLS=TOP_LIQUID_SYMBOLS,
        STATS=stats,
        LOGS=SYSTEM_LOGS[:80],
    )
    return HTMLResponse(content=html_out)


@app.get("/api/status")
async def api_status():
    _prune_old_logs()
    balance = await fetch_account_capital("USDC")
    stats = calculate_stats()
    scanner_list = [MARKET_SCANNER_CACHE[k] for k in MARKET_SCANNER_CACHE]
    return JSONResponse({
        "status": "success",
        "is_bot_active": IS_BOT_ACTIVE,
        "tf": CURRENT_TIMEFRAME,
        "candle_type": str(SETTINGS.get("candle_type", "normal")),
        "max_parallel": int(SETTINGS.get("max_parallel", 4)),
        "max_budget_cap": int(safe_float(SETTINGS.get("max_budget_cap"), 1000.0)),
        "compounding_enabled": bool(SETTINGS.get("compounding_enabled", False)),
        "current_stage": CURRENT_STAGE,
        "sk_time": get_sk_time_str(),
        "balance": round(balance, 2),
        "balance_ccy": ACTIVE_BALANCE_CCY,
        "stats": stats,
        "active_trades": ACTIVE_TRADES,
        "scanner": scanner_list,
        "history": CLOSED_TRADES_HISTORY[:30],
        "logs": SYSTEM_LOGS[:80],
        "logs_24h_count": len(SYSTEM_LOG_24H_ENTRIES if SYSTEM_LOG_24H_ENTRIES else SYSTEM_LOG_ENTRIES),
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
