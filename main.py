import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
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
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Template
import uvicorn

# --- OKX KLUCE & BEZPECNOST ---

OKX_API_KEY = os.getenv("OKX_API_KEY", "54ebe9fe-1fd0-443d-8f76-0cd1a3439ddb").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "FBD5C8332D88E3ED5662470CA9C3E813").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "Novyzeland111/").strip()

_DEFAULT_TG_TOKEN = "8870933918:AAEil9AyvlDninZkml_2SmfU695hwCZYJXQ"
_DEFAULT_TG_CHAT_ID = "9130979784"

# --- TELEGRAM NOTIFIKACIE & INTERAKTIVNY BOT ---

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", _DEFAULT_TG_TOKEN).strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", _DEFAULT_TG_CHAT_ID).strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

# Sukromne poziadavky (zostatok, nakup, predaj) -> OKX Demo EEA
_env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
OKX_DEMO_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or "www.okx.com" in _env_demo_url) else _env_demo_url
# Verejne trhove data (grafy/sviecky, tickery, instrumenty) -> OKX Live
OKX_PUBLIC_URL = os.getenv("OKX_PUBLIC_URL", "https://www.okx.com").strip().rstrip("/")
OKX_SIMULATED = os.getenv("OKX_SIMULATED", "1").strip()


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
        return "/var/data/apex_bjorgum_fib_state.json"
    except Exception:
        return "apex_bjorgum_fib_state.json"


STATE_FILE = _resolve_state_file_path()
LOG_RETENTION_SEC = 2 * 3600
LOG_24H_RETENTION_SEC = 24 * 3600
BALANCE_CACHE_TTL_SEC = 15.0
_BALANCE_429_BACKOFF_UNTIL = 0.0

ALLOWED_TIMEFRAMES = ["3m", "5m", "8m", "10m", "15m", "20m", "30m", "45m", "1h", "2h", "4h"]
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
CURRENT_STAGE = "STAV: Cisty start bota (Bjorgum T3 + HA + TV Fib 0.50/0.618/0.786/1.272)..."
MARKET_REGIME = "BULL"
IS_SIDEWAYS_MARKET = False
LAST_SIDEWAYS_ALERT_TS = 0.0
SIDEWAYS_ALERT_COOLDOWN_SEC = 1800
LAST_BALANCE_ERROR_LOG_TS = 0.0
LAST_BLOCK_LOG_TS: dict[str, float] = {}
ACTIVE_BALANCE_CCY = "USDC"
_BALANCE_CACHE: dict[str, tuple[float, float, str]] = {}
LAST_LOG_PRUNE_STR = "--"

INITIAL_TOP_SYMBOLS = [
    "SOL-USDC", "SUI-USDC", "DOGE-USDC", "ADA-USDC",
    "AVAX-USDC", "LINK-USDC", "TON-USDC", "NEAR-USDC",
    "APT-USDC", "TRX-USDC", "LTC-USDC", "PEPE-USDC",
    "AAVE-USDC", "UNI-USDC", "POL-USDC", "TIA-USDC",
    "PUMP-USDC"
]
TOP_LIQUID_SYMBOLS: list[str] = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS]

ACTIVE_TRADES: dict[str, dict] = {}
LAST_TRADE_TIME: dict[str, float] = {}
LAST_BUY_PRICE_BY_COIN: dict[str, float] = {}
LIVE_BAR_BUY_TRACKER: dict[str, str] = {}
CLOSED_TRADES_HISTORY: list[dict] = []
MARKET_SCANNER_CACHE: dict[str, dict] = {}
TOP_GAINER_SCANNER_CACHE: dict[str, dict] = {}
TOP_GAINER_PICK: dict = {}
LAST_TOP_GAINER_SCAN_STR: str = "--"
SHADOW_MODE_ENABLED: bool = False
SHADOW_TRADES: dict[str, dict] = {}
SHADOW_HISTORY: list[dict] = []
SYSTEM_LOG_ENTRIES: list[dict] = []
SYSTEM_LOG_24H_ENTRIES: list[dict] = []
SYSTEM_LOGS: list[str] = []
trade_lock = asyncio.Lock()

SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "use_btc_filter": False,
    "reentry_cooldown_sec": 120,
    "t3_fast_len": 5,
    "t3_slow_len": 8,
    "t3_alpha": 0.7,
    "forbid_red_ha_buy": True,
    "forbid_t3_both_down": True,
    "require_yellow_ha_buy": True,
    "allow_live_yellow_buy": True,
    "require_t3_fast_flip_blue": True,
    "sell_on_blue_red_outline_candle": True,
    "sell_on_live_blue_red_outline": True,
    "blue_red_wick_ratio_min": 0.08,
    "blue_red_require_t3_or_rev": False,
    "fib_pivot_len": 2,
    "show_1272": True,
    "show_050": True,
    "show_0618": True,
    "show_0786": True,
    "fib_buy_level": 0.786,
    "fib_tp_level": 1.272,
    "require_fib_buy_cross": True,
    "require_next_buy_above_fib": True,
    "lock_at_fib_1272": True,
    "use_fixed_sl": False,
    "fixed_sl_pct": 1.5,
    "use_trailing": True,
    "trail_pct": 1.5,
    "use_breakeven": True,
    "be_trigger_pct": 1.2,
    "use_trailing_tp": True,
    "ttp_callback_pct": 0.4,
    "use_anti_top": True,
    "max_candle_pump_pct": 0.9,
    "max_t3_dist_pct": 0.7,
    "max_upper_wick_ratio": 0.45,
    "max_entry_slip_pct": 0.35,
    "simulate_fees": True,
    "taker_fee_pct": 0.10,
}


def safe_float(val, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except Exception:
        return default


def get_sk_time_str() -> str:
    try:
        sk_tz = ZoneInfo("Europe/Bratislava")
    except Exception:
        sk_tz = timezone(timedelta(hours=1))
    return datetime.now(sk_tz).strftime("%H:%M:%S")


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
            "last_buy_prices": LAST_BUY_PRICE_BY_COIN,
            "history": CLOSED_TRADES_HISTORY[:100],
            "logs": SYSTEM_LOGS[:100],
            "log_entries": SYSTEM_LOG_ENTRIES[:100],
            "log_entries_24h": SYSTEM_LOG_24H_ENTRIES[:400],
        }
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception:
        pass


def load_persistent_data():
    global SETTINGS, ACTIVE_TRADES, LAST_BUY_PRICE_BY_COIN, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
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
        saved_active = payload.get("active_trades")
        if isinstance(saved_active, dict):
            ACTIVE_TRADES.clear()
            ACTIVE_TRADES.update(saved_active)
        saved_last_buy = payload.get("last_buy_prices")
        if isinstance(saved_last_buy, dict):
            LAST_BUY_PRICE_BY_COIN.clear()
            for k, v in saved_last_buy.items():
                LAST_BUY_PRICE_BY_COIN[str(k).upper()] = safe_float(v, 0.0)
        saved_history = payload.get("history")
        if isinstance(saved_history, list):
            CLOSED_TRADES_HISTORY[:] = saved_history[:200]
        saved_log_24h = payload.get("log_entries_24h")
        if isinstance(saved_log_24h, list):
            SYSTEM_LOG_24H_ENTRIES[:] = saved_log_24h[:1500]
        saved_log_2h = payload.get("log_entries")
        if isinstance(saved_log_2h, list):
            SYSTEM_LOG_ENTRIES[:] = saved_log_2h[:500]
        saved_logs_txt = payload.get("logs")
        if isinstance(saved_logs_txt, list):
            SYSTEM_LOGS[:] = saved_logs_txt[:200]
        if not SYSTEM_LOGS and SYSTEM_LOG_ENTRIES:
            SYSTEM_LOGS[:] = [e.get("line", "") for e in SYSTEM_LOG_ENTRIES[:200] if e.get("line")]
        _prune_old_logs()
    except Exception:
        pass


def log_event(msg: str, persist: bool = False):
    now_ts = time.time()
    ts = get_sk_time_str()
    line = f"[{ts}] {msg}"
    cat, sym = _detect_log_category_and_symbol(msg)
    entry_obj = {
        "ts": now_ts,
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
    if len(SYSTEM_LOG_24H_ENTRIES) > 1500:
        del SYSTEM_LOG_24H_ENTRIES[1500:]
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


def calc_ema_series(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    length = max(1, int(length))
    alpha = 2.0 / (length + 1.0)
    ema = [values[0]]
    for val in values[1:]:
        ema.append(val * alpha + ema[-1] * (1.0 - alpha))
    return ema


def calc_gd_series(values: list[float], length: int, alpha: float) -> list[float]:
    e1 = calc_ema_series(values, length)
    e2 = calc_ema_series(e1, length)
    return [e1[i] * (1.0 + alpha) - e2[i] * alpha for i in range(len(values))]


def calc_t3_series(values: list[float], length: int, alpha: float = 0.7) -> list[float]:
    if not values:
        return []
    g1 = calc_gd_series(values, length, alpha)
    g2 = calc_gd_series(g1, length, alpha)
    return calc_gd_series(g2, length, alpha)


def compute_heikin_ashi_series(candles_list: list) -> tuple[list[float], list[float], list[float], list[float]]:
    ha_o, ha_h, ha_l, ha_c = [], [], [], []
    for i, c in enumerate(candles_list):
        o = safe_float(c[1])
        h = safe_float(c[2])
        l = safe_float(c[3])
        cl = safe_float(c[4])
        c_val = (o + h + l + cl) / 4.0
        if i == 0:
            o_val = (o + cl) / 2.0
        else:
            o_val = (ha_o[-1] + ha_c[-1]) / 2.0
        h_val = max(h, o_val, c_val)
        l_val = min(l, o_val, c_val)
        ha_o.append(o_val)
        ha_h.append(h_val)
        ha_l.append(l_val)
        ha_c.append(c_val)
    return ha_o, ha_h, ha_l, ha_c


def evaluate_blue_red_outline_signal(
    ha_o_val: float,
    ha_c_val: float,
    raw_o_val: float,
    raw_h_val: float,
    raw_l_val: float,
    raw_c_val: float,
    t3_fast_curr: float,
    t3_fast_prev: float | None,
    t3_slow_curr: float,
    wick_ratio_min: float = 0.12,
    require_t3_or_rev: bool = False,
    prev_ha_o: float | None = None,
    prev_ha_c: float | None = None,
    consecutive_blue_count: int = 0,
) -> tuple[bool, bool]:
    is_blue_ha = ha_c_val >= ha_o_val
    if not is_blue_ha:
        return False, False

    body_top = max(raw_o_val, raw_c_val)
    body_bot = min(raw_o_val, raw_c_val)
    upper_wick = max(0.0, raw_h_val - body_top)
    lower_wick = max(0.0, body_bot - raw_l_val)
    candle_rng = max(1e-9, raw_h_val - raw_l_val)
    upper_wick_ratio = upper_wick / candle_rng
    body_to_range_ratio = abs(raw_c_val - raw_o_val) / candle_rng

    t3_fast_dropping = (t3_fast_prev is not None) and (t3_fast_curr < t3_fast_prev)
    below_t3_slow_above_fast = (ha_c_val < t3_slow_curr) and (t3_fast_curr >= t3_slow_curr)
    raw_bear_close = raw_c_val < raw_o_val
    doji_or_weak_body = body_to_range_ratio <= 0.18 and (upper_wick > 0.0 or lower_wick > 0.0)
    follow_up_blue_after_streak = (consecutive_blue_count >= 2) and (
        upper_wick > 0.0 or raw_bear_close or t3_fast_dropping or (prev_ha_c is not None and ha_c_val < prev_ha_c)
    )

    has_red_outline_visual = (
        (upper_wick_ratio >= wick_ratio_min)
        or raw_bear_close
        or t3_fast_dropping
        or below_t3_slow_above_fast
        or doji_or_weak_body
        or follow_up_blue_after_streak
    )

    if not has_red_outline_visual:
        return False, False

    if require_t3_or_rev:
        triggered = (
            t3_fast_dropping
            or below_t3_slow_above_fast
            or raw_bear_close
            or follow_up_blue_after_streak
            or (upper_wick_ratio >= max(wick_ratio_min, 0.20))
        )
    else:
        triggered = True

    return triggered, has_red_outline_visual


def compute_pivot_fib_levels(
    highs: list[float],
    lows: list[float],
    pivot_len: int,
    buy_level: float = 0.786,
    tp_level: float = 1.272,
    show_1272: bool = True,
    show_050: bool = True,
    show_0618: bool = True,
    show_0786: bool = True,
) -> dict[str, float | None]:
    """
    Presne kopiruje Pine Script logiku (nOVY FIB.txt):
    ph = ta.pivothigh(high, pivotLen, pivotLen)
    pl = ta.pivotlow(low, pivotLen, pivotLen)
    Pri kazdom potvrdenom pivote prepisuje lastHigh a lastLow,
    a vzdy pocita ciste hladiny z lastHigh a lastLow (bez blokovania vstupu, ak je nejake zobrazenie vypnute).
    """
    p_len = max(1, min(10, int(pivot_len)))
    n = len(highs)
    last_high: float | None = None
    last_low: float | None = None

    for i in range(n):
        if i >= 2 * p_len:
            p_idx = i - p_len
            left_h = highs[p_idx - p_len: p_idx]
            right_h = highs[p_idx + 1: p_idx + p_len + 1]
            cand_h = highs[p_idx]
            if left_h and right_h and all(cand_h > x for x in left_h) and all(cand_h >= x for x in right_h):
                last_high = cand_h

            left_l = lows[p_idx - p_len: p_idx]
            right_l = lows[p_idx + 1: p_idx + p_len + 1]
            cand_l = lows[p_idx]
            if left_l and right_l and all(cand_l < x for x in left_l) and all(cand_l <= x for x in right_l):
                last_low = cand_l

    raw_050: float | None = None
    raw_0618: float | None = None
    raw_0786: float | None = None
    raw_1272: float | None = None

    if last_high is not None and last_low is not None and last_high > last_low:
        diff = last_high - last_low
        raw_050 = last_high - diff * 0.50
        raw_0618 = last_high - diff * 0.618
        raw_0786 = last_high - diff * 0.786
        raw_1272 = last_high + diff * 0.272

    fib_050 = raw_050 if show_050 else None
    fib_0618 = raw_0618 if show_0618 else None
    fib_0786 = raw_0786 if show_0786 else None
    fib_1272 = raw_1272 if show_1272 else None

    level_map = {
        0.5: raw_050,
        0.618: raw_0618,
        0.786: raw_0786,
    }
    fib_buy = level_map.get(round(float(buy_level), 3))
    if fib_buy is None and last_high is not None and last_low is not None and last_high > last_low:
        fib_buy = last_high - (last_high - last_low) * float(buy_level)

    if abs(float(tp_level) - 1.272) < 1e-6:
        fib_tp = raw_1272
    elif last_high is not None and last_low is not None and last_high > last_low:
        fib_tp = last_high + (last_high - last_low) * max(0.0, float(tp_level) - 1.0)
    else:
        fib_tp = None

    return {
        "last_high": last_high,
        "last_low": last_low,
        "fib_050": fib_050,
        "fib_0618": fib_0618,
        "fib_0786": fib_0786,
        "fib_1272": fib_1272,
        "raw_050": raw_050,
        "raw_0618": raw_0618,
        "raw_0786": raw_0786,
        "raw_1272": raw_1272,
        "fib_buy": fib_buy,
        "fib_tp": fib_tp,
    }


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
    usable_len = (len(asc) // factor) * factor
    if usable_len < factor:
        return []
    asc = asc[-usable_len:]
    grouped = []
    for i in range(0, len(asc), factor):
        chunk = asc[i:i + factor]
        first_c = chunk[0]
        last_c = chunk[-1]
        ts_val = str(first_c[0])
        o_val = safe_float(first_c[1])
        h_val = max(safe_float(c[2]) for c in chunk)
        l_val = min(safe_float(c[3]) for c in chunk)
        c_val = safe_float(last_c[4])
        v_val = sum(safe_float(c[5]) for c in chunk)
        vol_ccy_val = sum(safe_float(c[6]) if len(c) > 6 else 0.0 for c in chunk)
        vol_ccy_quote_val = sum(safe_float(c[7]) if len(c) > 7 else 0.0 for c in chunk)
        confirm_val = str(last_c[8]) if len(last_c) > 8 else "1"
        grouped.append([
            ts_val,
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
        need_limit = min(300, max(120, orig_limit * factor + factor))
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

    is_transient_503 = str(first_res.get("code")) in {"503", "-1"} or "503" in str(first_res.get("msg", ""))
    if is_transient_503:
        for fb in fallback_bases:
            fb_res = _okx_single_base_request_sync(fb, method, request_path, body)
            if fb_res.get("code") == "0":
                now_ts = time.time()
                if now_ts - _LAST_503_FALLBACK_LOG_TS >= 300:
                    _LAST_503_FALLBACK_LOG_TS = now_ts
                    log_event(f"OKX {primary_base} vratil 503 - automaticky prepnute na zalozny {fb} (Demo).")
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
                if now_ts - LAST_BALANCE_ERROR_LOG_TS >= 300:
                    LAST_BALANCE_ERROR_LOG_TS = now_ts
                    log_event(f"OKX zostatok docasne zatazeny ({err_code}) - pouzivam posledny zostatok {cached[1]:.2f} {cached[2]}.")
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
    }
    CLOSED_TRADES_HISTORY.insert(0, trade_rec)
    if len(CLOSED_TRADES_HISTORY) > 200:
        del CLOSED_TRADES_HISTORY[200:]
    if persist:
        save_persistent_data()


def calculate_shadow_stats() -> dict:
    total = len(SHADOW_HISTORY)
    wins = sum(1 for t in SHADOW_HISTORY if safe_float(t.get("pnl_usdc")) > 0)
    losses = total - wins
    total_pnl = sum(safe_float(t.get("pnl_usdc")) for t in SHADOW_HISTORY)
    win_rate = (wins / total * 100.0) if total > 0 else 0.0
    return {
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "total_pnl": round(total_pnl, 2),
        "win_rate": round(win_rate, 1),
    }


def record_shadow_trade(symbol: str, pnl_pct: float, pnl_usdc: float, reason: str):
    SHADOW_HISTORY.insert(0, {
        "time": get_sk_time_str(),
        "symbol": symbol,
        "pnl_pct": round(pnl_pct, 2),
        "pnl_usdc": round(pnl_usdc, 2),
        "reason": reason,
    })
    if len(SHADOW_HISTORY) > 100:
        del SHADOW_HISTORY[100:]


def update_shadow_trades_from_scanner():
    if not SHADOW_MODE_ENABLED:
        return
    for coin_key, sc in list(MARKET_SCANNER_CACHE.items()):
        cur_p = safe_float(sc.get("price"), 0.0)
        sym = str(sc.get("symbol") or f"{coin_key}-USDC")
        if cur_p <= 0:
            continue
        if coin_key in SHADOW_TRADES:
            st = SHADOW_TRADES[coin_key]
            ent_p = safe_float(st.get("entry_price"), cur_p)
            hi_p = max(safe_float(st.get("highest_price"), ent_p), cur_p)
            st["current_price"] = cur_p
            st["highest_price"] = hi_p
            pnl_pct = ((cur_p - ent_p) / ent_p * 100.0) if ent_p > 0 else 0.0
            inv = safe_float(st.get("invested_usdc"), 100.0)
            pnl_u = inv * (pnl_pct / 100.0)
            st["live_pnl_pct"] = round(pnl_pct, 2)
            st["live_pnl_usdc"] = round(pnl_u, 2)
            if str(sc.get("signal", "")) == "SELL" or pnl_pct <= -2.5 or pnl_pct >= 5.0:
                reason_txt = sc.get("exec_signal") or ("Shadow TP/SL" if pnl_pct >= 0 else "Shadow Stop")
                record_shadow_trade(sym, pnl_pct, pnl_u, str(reason_txt))
                del SHADOW_TRADES[coin_key]
        else:
            if str(sc.get("signal", "")) == "BUY" and len(SHADOW_TRADES) < int(SETTINGS.get("max_parallel", 4)):
                SHADOW_TRADES[coin_key] = {
                    "market_pair": sym,
                    "entry_price": cur_p,
                    "current_price": cur_p,
                    "highest_price": cur_p,
                    "invested_usdc": 100.0,
                    "live_pnl_pct": 0.0,
                    "live_pnl_usdc": 0.0,
                    "bought_at": get_sk_time_str(),
                }


def scan_top_gainers_ai_sync(bar_tf: str = "15m") -> dict:
    global TOP_GAINER_SCANNER_CACHE, TOP_GAINER_PICK, LAST_TOP_GAINER_SCAN_STR
    try:
        t_res = okx_public_request_sync("/api/v5/market/tickers?instType=SPOT")
        if t_res.get("code") != "0" or not t_res.get("data"):
            return TOP_GAINER_PICK
        gainers = []
        for t in t_res["data"]:
            inst = str(t.get("instId", ""))
            if not inst.endswith("-USDC") or inst in EXCLUDED_SYMBOLS:
                continue
            last_p = safe_float(t.get("last"), 0.0)
            open_24h = safe_float(t.get("open24h"), 0.0)
            vol_24h = safe_float(t.get("volCcy24h"), 0.0)
            if last_p <= 0 or open_24h <= 0 or vol_24h < 250000.0:
                continue
            chg_pct = ((last_p - open_24h) / open_24h) * 100.0
            if chg_pct > 0:
                gainers.append((chg_pct, vol_24h, last_p, inst))
        gainers.sort(key=lambda x: x[0], reverse=True)
        top_candidates = gainers[:10]
        if not top_candidates:
            return TOP_GAINER_PICK
        new_cache: dict[str, dict] = {}
        best_pick: dict | None = None
        best_score = -1.0
        fast_len = max(1, int(SETTINGS.get("t3_fast_len", 5)))
        slow_len = max(1, int(SETTINGS.get("t3_slow_len", 8)))
        alpha = max(0.05, min(0.99, safe_float(SETTINGS.get("t3_alpha"), 0.7)))
        pivot_len = max(1, min(10, int(SETTINGS.get("fib_pivot_len", 2))))
        fib_buy_lvl = safe_float(SETTINGS.get("fib_buy_level"), 0.786)
        fib_tp_lvl = max(1.01, safe_float(SETTINGS.get("fib_tp_level"), 1.272))

        for chg_pct, vol_24h, last_p, inst in top_candidates:
            coin_k = inst.split("-")[0]
            c_res = okx_public_request_sync(f"/api/v5/market/candles?instId={inst}&bar={bar_tf}&limit=300")
            ha_lbl = "NEUTRAL"
            t3_dir_txt = "T3 NEUTRAL"
            fib_050_val = 0.0
            fib_0618_val = 0.0
            fib_0786_val = 0.0
            fib_1272_val = 0.0
            t3_fast_val = 0.0
            status_color = "muted"
            exec_sig = f"CAKAJ · {t3_dir_txt}"
            ai_score = 40.0
            risk_note = "Zakladny skener"

            if c_res.get("code") == "0" and c_res.get("data") and len(c_res["data"]) >= 25:
                candles = list(reversed(c_res["data"]))
                closed = candles[:-1]
                raw_h_c = [safe_float(c[2]) for c in closed]
                raw_l_c = [safe_float(c[3]) for c in closed]
                ha_o_c, _, _, ha_c_c = compute_heikin_ashi_series(closed)
                ha_o_all, _, _, ha_c_all = compute_heikin_ashi_series(candles)
                t3_fast_all = calc_t3_series(ha_c_all, fast_len, alpha)
                t3_slow_all = calc_t3_series(ha_c_all, slow_len, alpha)
                fib_levels = compute_pivot_fib_levels(
                    raw_h_c,
                    raw_l_c,
                    pivot_len,
                    buy_level=fib_buy_lvl,
                    tp_level=fib_tp_lvl,
                    show_1272=bool(SETTINGS.get("show_1272", True)),
                    show_050=bool(SETTINGS.get("show_050", True)),
                    show_0618=bool(SETTINGS.get("show_0618", True)),
                    show_0786=bool(SETTINGS.get("show_0786", True)),
                )
                idx_l = len(candles) - 1
                idx_c = len(closed) - 1
                c_live = ha_c_all[idx_l]
                o_live = ha_o_all[idx_l]
                is_red_live = c_live < o_live
                is_blue_live = c_live >= o_live
                t3_fast_val = t3_fast_all[idx_l]
                fib_050_val = safe_float(fib_levels.get("fib_050"), 0.0)
                fib_0618_val = safe_float(fib_levels.get("fib_0618"), 0.0)
                fib_0786_val = safe_float(fib_levels.get("fib_0786"), 0.0)
                fib_1272_val = safe_float(fib_levels.get("fib_1272"), 0.0)
                ref_buy_lvl = safe_float(fib_levels.get("fib_buy"), safe_float(fib_levels.get("raw_0786"), fib_0786_val or fib_0618_val))

                t3_both_down = (idx_l >= 1) and (t3_fast_all[idx_l] < t3_fast_all[idx_l - 1]) and (t3_slow_all[idx_l] < t3_slow_all[idx_l - 1])
                t3_fast_up = (idx_l >= 1) and (t3_fast_all[idx_l] > t3_fast_all[idx_l - 1])
                is_yellow_live = (not is_red_live) and (c_live > t3_slow_all[idx_l]) and (t3_fast_all[idx_l] <= t3_slow_all[idx_l] or (idx_c >= 1 and ha_c_c[idx_c - 1] < ha_o_c[idx_c - 1]))

                live_c = candles[idx_l]
                streak_blue_tg = 0
                for k_idx in range(idx_l, -1, -1):
                    if ha_c_all[k_idx] >= ha_o_all[k_idx]:
                        streak_blue_tg += 1
                    else:
                        break
                _, has_red_out_live = evaluate_blue_red_outline_signal(
                    ha_o_val=o_live,
                    ha_c_val=c_live,
                    raw_o_val=safe_float(live_c[1]),
                    raw_h_val=safe_float(live_c[2]),
                    raw_l_val=safe_float(live_c[3]),
                    raw_c_val=safe_float(live_c[4]),
                    t3_fast_curr=t3_fast_all[idx_l],
                    t3_fast_prev=(t3_fast_all[idx_l - 1] if idx_l >= 1 else None),
                    t3_slow_curr=t3_slow_all[idx_l],
                    wick_ratio_min=safe_float(SETTINGS.get("blue_red_wick_ratio_min"), 0.12),
                    require_t3_or_rev=bool(SETTINGS.get("blue_red_require_t3_or_rev", False)),
                    prev_ha_o=(ha_o_all[idx_l - 1] if idx_l >= 1 else None),
                    prev_ha_c=(ha_c_all[idx_l - 1] if idx_l >= 1 else None),
                    consecutive_blue_count=streak_blue_tg,
                )

                if is_red_live:
                    ha_lbl = "CERVENA HA"
                elif is_yellow_live:
                    ha_lbl = "ZLTA + MODRY LEM"
                elif is_blue_live and has_red_out_live:
                    ha_lbl = "MODRA + CERV. LEM"
                elif is_blue_live:
                    ha_lbl = "MODRA HA"
                t3_dir_txt = "T3 DOLU (R+S)" if t3_both_down else ("T3 FAST MODRA" if t3_fast_up else "T3 KLESA")

                score = 50.0
                if vol_24h >= 2000000:
                    score += 10.0
                elif vol_24h >= 800000:
                    score += 5.0
                if chg_pct > 25.0:
                    score -= min(22.0, (chg_pct - 25.0) * 0.6)
                elif 3.0 <= chg_pct <= 18.0:
                    score += 8.0
                if is_red_live:
                    score -= 30.0
                elif is_yellow_live:
                    score += 18.0
                elif is_blue_live:
                    score += 8.0
                if has_red_out_live:
                    score -= 12.0
                if t3_both_down:
                    score -= 25.0
                elif t3_fast_up:
                    score += 14.0
                near_fib = (ref_buy_lvl > 0 and abs(c_live - ref_buy_lvl) / ref_buy_lvl <= 0.02)
                above_fib = (ref_buy_lvl > 0 and c_live >= ref_buy_lvl)
                if near_fib and above_fib:
                    score += 14.0
                elif near_fib:
                    score += 6.0
                ai_score = max(0.0, min(99.0, round(score, 1)))

                if is_red_live or t3_both_down:
                    status_color = "red"
                    exec_sig = "BLOK (CERVENA HA)" if is_red_live else "BLOK (T3 DOLU)"
                    risk_note = "Riziko: klesajuci pohyb"
                elif (is_yellow_live or is_blue_live) and t3_fast_up and above_fib and not has_red_out_live:
                    status_color = "green"
                    exec_sig = f"AI TOP SAFE · BUY ({fib_buy_lvl})"
                    risk_note = f"Bezpecny odraz nad {fib_buy_lvl}"
                elif near_fib or is_yellow_live:
                    status_color = "yellow"
                    exec_sig = f"PRIPRAVA ({fib_buy_lvl}) · {t3_dir_txt}"
                    risk_note = f"Sleduje sa {fib_buy_lvl} / obrat"
                else:
                    status_color = "muted"
                    exec_sig = f"CAKAJ · {t3_dir_txt}"
                    risk_note = "Caka na potvrdenie"

            entry = {
                "symbol": inst,
                "coin": coin_k,
                "gain_24h_pct": round(chg_pct, 2),
                "vol_24h_m": round(vol_24h / 1e6, 2),
                "price": round(last_p, 5),
                "t3_fast": round(t3_fast_val, 5),
                "fib_050": round(fib_050_val, 5),
                "fib_0618": round(fib_0618_val, 5),
                "fib_0786": round(fib_0786_val, 5),
                "fib_1272": round(fib_1272_val, 5),
                "ha_state": ha_lbl,
                "t3_dir": t3_dir_txt,
                "ai_score": ai_score,
                "status_color": status_color,
                "exec_signal": exec_sig,
                "risk_note": risk_note,
            }
            new_cache[coin_k] = entry
            is_safe_candidate = ("CERVENA" not in ha_lbl) and ("T3 DOLU" not in t3_dir_txt)
            eff_score = ai_score + (15.0 if is_safe_candidate else -35.0)
            if eff_score > best_score:
                best_score = eff_score
                best_pick = dict(entry)

        TOP_GAINER_SCANNER_CACHE.clear()
        TOP_GAINER_SCANNER_CACHE.update(new_cache)
        if best_pick:
            TOP_GAINER_PICK = best_pick
        LAST_TOP_GAINER_SCAN_STR = get_sk_time_str()
        return TOP_GAINER_PICK
    except Exception as e:
        log_event(f"Chyba v AI Top Gainer skeneri: {e}")
        return TOP_GAINER_PICK


async def scan_top_gainers_ai(bar_tf: str = "15m") -> dict:
    return await asyncio.to_thread(scan_top_gainers_ai_sync, bar_tf)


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


def get_market_regime_and_sideways_sync(bar_tf: str = "15m") -> tuple[str, bool]:
    try:
        tf_clean = str(bar_tf).lower().strip()
        res = okx_public_request_sync(f"/api/v5/market/candles?instId=BTC-USDC&bar={tf_clean}&limit=60")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 25:
            return "BULL", False
        candles = list(reversed(res["data"]))[:-1]
        closes = [safe_float(c[4]) for c in candles if safe_float(c[4]) > 0]
        highs = [safe_float(c[2]) for c in candles if safe_float(c[2]) > 0]
        lows = [safe_float(c[3]) for c in candles if safe_float(c[3]) > 0]
        if len(closes) < 20:
            return "BULL", False

        ema_fast = calc_ema_series(closes, 9)
        ema_slow = calc_ema_series(closes, 21)
        crosses = 0
        for i in range(1, len(closes)):
            prev_diff = ema_fast[i - 1] - ema_slow[i - 1]
            curr_diff = ema_fast[i] - ema_slow[i]
            if (prev_diff <= 0 < curr_diff) or (prev_diff >= 0 > curr_diff):
                crosses += 1

        recent_win = closes[-15:]
        rng_pct = ((max(highs[-15:]) - min(lows[-15:])) / recent_win[0] * 100.0) if recent_win[0] > 0 else 0.0
        if tf_clean in ("3m", "5m", "8m", "10m"):
            min_crosses, max_rng_pct = 6, 0.90
        elif tf_clean in ("15m", "20m"):
            min_crosses, max_rng_pct = 5, 1.45
        elif tf_clean in ("30m", "45m", "1h"):
            min_crosses, max_rng_pct = 4, 2.20
        else:
            min_crosses, max_rng_pct = 4, 3.20

        is_sideways = (crosses >= min_crosses) and (rng_pct < max_rng_pct)
        if is_sideways:
            return "SIDEWAYS", True
        regime = "BULL" if ema_fast[-1] >= ema_slow[-1] else "BEAR"
        return regime, False
    except Exception:
        return "BULL", False


async def get_market_regime_and_sideways(bar_tf: str = "15m") -> tuple[str, bool]:
    return await asyncio.to_thread(get_market_regime_and_sideways_sync, bar_tf)


def check_btc_health_sync() -> bool:
    if not SETTINGS.get("use_btc_filter", False):
        return True
    try:
        res = okx_public_request_sync("/api/v5/market/candles?instId=BTC-USDC&bar=15m&limit=40")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 20:
            return True
        closes = [safe_float(c[4]) for c in reversed(res["data"]) if safe_float(c[4]) > 0]
        if len(closes) < 15:
            return True
        ema20 = calc_ema_series(closes, 20)[-1]
        return closes[-1] >= ema20 * 0.992
    except Exception:
        return True


async def check_btc_health() -> bool:
    return await asyncio.to_thread(check_btc_health_sync)


def update_top_liquid_symbols_sync():
    global TOP_LIQUID_SYMBOLS
    try:
        res = okx_public_request_sync("/api/v5/market/tickers?instType=SPOT")
        if res.get("code") != "0" or not res.get("data"):
            log_event(f"Nepodarilo sa nacitat tickery pre symboly: {res.get('msg')}")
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


def evaluate_bjorgum_fib_strategy_sync(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    global MARKET_SCANNER_CACHE
    coin_key = symbol.split("-")[0]

    try:
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=300")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 25:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol, "price": 0.0, "t3_fast": 0.0,
                "fib_050": 0.0, "fib_0618": 0.0, "fib_0786": 0.0, "fib_1272": 0.0,
                "ha_state": "--", "status_color": "muted",
                "exec_signal": "CAKAJ", "signal": "CHYBA DAT", "is_green": False,
                "live_bar_ts": ""
            }
            return {"buy": False, "sell": False, "sell_reason": "", "fib_buy": None, "fib_tp": None, "last_closed_price": 0.0, "block_reason": "", "live_bar_ts": ""}

        candles = list(reversed(res["data"]))
        closed = candles[:-1]
        live_bar = candles[-1]
        live_bar_ts = str(live_bar[0]) if live_bar else ""

        if len(closed) < 20:
            return {"buy": False, "sell": False, "sell_reason": "", "fib_buy": None, "fib_tp": None, "last_closed_price": 0.0, "block_reason": "", "live_bar_ts": live_bar_ts}

        raw_h_c = [safe_float(c[2]) for c in closed]
        raw_l_c = [safe_float(c[3]) for c in closed]
        raw_h_all = [safe_float(c[2]) for c in candles]
        raw_l_all = [safe_float(c[3]) for c in candles]

        ha_o_c, ha_h_c, ha_l_c, ha_c_c = compute_heikin_ashi_series(closed)
        fast_len = max(1, int(SETTINGS.get("t3_fast_len", 5)))
        slow_len = max(1, int(SETTINGS.get("t3_slow_len", 8)))
        alpha = max(0.05, min(0.99, safe_float(SETTINGS.get("t3_alpha"), 0.7)))

        t3_fast_c = calc_t3_series(ha_c_c, fast_len, alpha)
        t3_slow_c = calc_t3_series(ha_c_c, slow_len, alpha)

        pivot_len = max(1, min(10, int(SETTINGS.get("fib_pivot_len", 2))))
        fib_buy_lvl = safe_float(SETTINGS.get("fib_buy_level"), 0.786)
        fib_tp_lvl = max(1.01, safe_float(SETTINGS.get("fib_tp_level"), 1.272))
        show_1272 = bool(SETTINGS.get("show_1272", True))
        show_050 = bool(SETTINGS.get("show_050", True))
        show_0618 = bool(SETTINGS.get("show_0618", True))
        show_0786 = bool(SETTINGS.get("show_0786", True))

        fib_closed = compute_pivot_fib_levels(
            raw_h_c, raw_l_c, pivot_len,
            buy_level=fib_buy_lvl, tp_level=fib_tp_lvl,
            show_1272=show_1272, show_050=show_050, show_0618=show_0618, show_0786=show_0786,
        )

        ha_o_all, ha_h_all, ha_l_all, ha_c_all = compute_heikin_ashi_series(candles)
        t3_fast_all = calc_t3_series(ha_c_all, fast_len, alpha)
        t3_slow_all = calc_t3_series(ha_c_all, slow_len, alpha)
        fib_all = compute_pivot_fib_levels(
            raw_h_all, raw_l_all, pivot_len,
            buy_level=fib_buy_lvl, tp_level=fib_tp_lvl,
            show_1272=show_1272, show_050=show_050, show_0618=show_0618, show_0786=show_0786,
        )

        # Pouzivame presne zhodne hodnoty ako v Pine Scripte (nOVY FIB.txt) z uzavretých sviečok
        fib_050 = fib_closed["fib_050"] if fib_closed["fib_050"] is not None else fib_all["fib_050"]
        fib_0618 = fib_closed["fib_0618"] if fib_closed["fib_0618"] is not None else fib_all["fib_0618"]
        fib_0786 = fib_closed["fib_0786"] if fib_closed["fib_0786"] is not None else fib_all["fib_0786"]
        fib_1272 = fib_closed["fib_1272"] if fib_closed["fib_1272"] is not None else fib_all["fib_1272"]
        fib_buy = fib_closed["fib_buy"] if fib_closed["fib_buy"] is not None else fib_all["fib_buy"]
        fib_tp = fib_closed["fib_tp"] if fib_closed["fib_tp"] is not None else fib_all["fib_tp"]

        idx_c = len(closed) - 1
        idx_l = len(candles) - 1

        c_closed = ha_c_c[idx_c]
        o_closed = ha_o_c[idx_c]
        h_closed = ha_h_c[idx_c]
        l_closed = ha_l_c[idx_c]
        is_red_ha_closed = c_closed < o_closed

        c_live = ha_c_all[idx_l]
        o_live = ha_o_all[idx_l]
        h_live = ha_h_all[idx_l]
        l_live = ha_l_all[idx_l]
        is_red_ha_live = c_live < o_live
        is_blue_ha_live = c_live >= o_live

        t3_fast_down_closed = (idx_c >= 1) and (t3_fast_c[idx_c] < t3_fast_c[idx_c - 1])
        t3_slow_down_closed = (idx_c >= 1) and (t3_slow_c[idx_c] < t3_slow_c[idx_c - 1])
        t3_both_down_closed = t3_fast_down_closed and t3_slow_down_closed

        t3_fast_down_live = (idx_l >= 1) and (t3_fast_all[idx_l] < t3_fast_all[idx_l - 1])
        t3_slow_down_live = (idx_l >= 1) and (t3_slow_all[idx_l] < t3_slow_all[idx_l - 1])
        t3_both_down_live = t3_fast_down_live and t3_slow_down_live

        t3_fast_blue_closed = (idx_c >= 1) and (t3_fast_c[idx_c] > t3_fast_c[idx_c - 1])
        t3_fast_red_prev_closed = (idx_c >= 2) and (t3_fast_c[idx_c - 1] <= t3_fast_c[idx_c - 2])
        t3_fast_flip_closed = t3_fast_blue_closed and t3_fast_red_prev_closed

        t3_fast_blue_live = (idx_l >= 1) and (t3_fast_all[idx_l] > t3_fast_all[idx_l - 1])
        t3_fast_red_prev_live = (idx_l >= 2) and (t3_fast_all[idx_l - 1] <= t3_fast_all[idx_l - 2])
        t3_fast_flip_live = t3_fast_blue_live and (t3_fast_red_prev_live or t3_fast_flip_closed)

        if bool(SETTINGS.get("require_t3_fast_flip_blue", True)):
            t3_fast_cond_closed = t3_fast_flip_closed
            t3_fast_cond_live = t3_fast_flip_live or (t3_fast_blue_live and t3_fast_flip_closed)
        else:
            t3_fast_cond_closed = not t3_fast_down_closed
            t3_fast_cond_live = not t3_fast_down_live

        is_yellow_ha_closed = (not is_red_ha_closed) and (c_closed > t3_slow_c[idx_c]) and (t3_fast_c[idx_c] <= t3_slow_c[idx_c] or (idx_c >= 1 and ha_c_c[idx_c - 1] < ha_o_c[idx_c - 1]))
        was_yellow_prev_closed = (idx_c >= 1) and (ha_c_c[idx_c - 1] >= ha_o_c[idx_c - 1]) and (ha_c_c[idx_c - 1] > t3_slow_c[idx_c - 1]) and (t3_fast_c[idx_c - 1] <= t3_slow_c[idx_c - 1])

        is_yellow_ha_live = (not is_red_ha_live) and (c_live > t3_slow_all[idx_l]) and (t3_fast_all[idx_l] <= t3_slow_all[idx_l] or is_yellow_ha_closed or (idx_l >= 1 and ha_c_all[idx_l - 1] < ha_o_all[idx_l - 1]))

        if bool(SETTINGS.get("require_yellow_ha_buy", True)):
            yellow_cond_closed = is_yellow_ha_closed and (not was_yellow_prev_closed or t3_fast_flip_closed)
            yellow_cond_live = is_yellow_ha_live
        else:
            yellow_cond_closed = not is_red_ha_closed
            yellow_cond_live = not is_red_ha_live

        fib_ok_closed = True
        fib_ok_live_above = True
        if fib_buy is not None and fib_buy > 0:
            if bool(SETTINGS.get("require_fib_buy_cross", True)):
                prev_low = ha_l_c[idx_c - 1] if idx_c >= 1 else l_closed
                prev_cl = ha_c_c[idx_c - 1] if idx_c >= 1 else c_closed
                fib_ok_closed = (l_closed <= fib_buy <= h_closed) or (prev_cl < fib_buy <= c_closed) or (prev_low < fib_buy and c_closed >= fib_buy)
            else:
                fib_ok_closed = c_closed >= fib_buy
            fib_ok_live_above = (c_live >= fib_buy) and ((l_live <= fib_buy * 1.003) or (l_closed <= fib_buy * 1.003) or fib_ok_closed)
        else:
            fib_ok_closed = False
            fib_ok_live_above = False

        raw_h = safe_float(closed[idx_c][2])
        raw_l = safe_float(closed[idx_c][3])
        raw_o = safe_float(closed[idx_c][1])
        raw_c = safe_float(closed[idx_c][4])

        wick_ratio_min = max(0.01, min(0.90, safe_float(SETTINGS.get("blue_red_wick_ratio_min"), 0.12)))
        req_t3_or_rev = bool(SETTINGS.get("blue_red_require_t3_or_rev", False))
        sell_blue_red_enabled = bool(SETTINGS.get("sell_on_blue_red_outline_candle", True))
        sell_live_blue_red_enabled = bool(SETTINGS.get("sell_on_live_blue_red_outline", True))

        streak_blue_closed = 0
        for k_idx in range(idx_c, -1, -1):
            if ha_c_c[k_idx] >= ha_o_c[k_idx]:
                streak_blue_closed += 1
            else:
                break

        streak_blue_live = 0
        for k_idx in range(idx_l, -1, -1):
            if ha_c_all[k_idx] >= ha_o_all[k_idx]:
                streak_blue_live += 1
            else:
                break

        closed_triggered, closed_visual_outline = evaluate_blue_red_outline_signal(
            ha_o_val=o_closed,
            ha_c_val=c_closed,
            raw_o_val=raw_o,
            raw_h_val=raw_h,
            raw_l_val=raw_l,
            raw_c_val=raw_c,
            t3_fast_curr=t3_fast_c[idx_c],
            t3_fast_prev=(t3_fast_c[idx_c - 1] if idx_c >= 1 else None),
            t3_slow_curr=t3_slow_c[idx_c],
            wick_ratio_min=wick_ratio_min,
            require_t3_or_rev=req_t3_or_rev,
            prev_ha_o=(ha_o_c[idx_c - 1] if idx_c >= 1 else None),
            prev_ha_c=(ha_c_c[idx_c - 1] if idx_c >= 1 else None),
            consecutive_blue_count=streak_blue_closed,
        )

        live_triggered, live_visual_outline = evaluate_blue_red_outline_signal(
            ha_o_val=o_live,
            ha_c_val=c_live,
            raw_o_val=safe_float(live_bar[1]),
            raw_h_val=safe_float(live_bar[2]),
            raw_l_val=safe_float(live_bar[3]),
            raw_c_val=safe_float(live_bar[4]),
            t3_fast_curr=t3_fast_all[idx_l],
            t3_fast_prev=(t3_fast_all[idx_l - 1] if idx_l >= 1 else None),
            t3_slow_curr=t3_slow_all[idx_l],
            wick_ratio_min=wick_ratio_min,
            require_t3_or_rev=req_t3_or_rev,
            prev_ha_o=(ha_o_all[idx_l - 1] if idx_l >= 1 else None),
            prev_ha_c=(ha_c_all[idx_l - 1] if idx_l >= 1 else None),
            consecutive_blue_count=streak_blue_live,
        )

        blue_red_outline_exit = sell_blue_red_enabled and (
            closed_triggered or (sell_live_blue_red_enabled and live_triggered)
        )
        has_red_outline_any = closed_visual_outline or live_visual_outline

        is_in_trade = coin_key in ACTIVE_TRADES
        final_buy = False
        is_live_entry = False
        block_reason = ""

        hard_red_ha = bool(SETTINGS.get("forbid_red_ha_buy", True)) and (is_red_ha_live or is_red_ha_closed)
        hard_t3_down = bool(SETTINGS.get("forbid_t3_both_down", True)) and (t3_both_down_live or t3_both_down_closed)

        if not is_in_trade:
            closed_setup = t3_fast_cond_closed and yellow_cond_closed and fib_ok_closed
            live_yellow_setup = (
                bool(SETTINGS.get("allow_live_yellow_buy", True))
                and is_yellow_ha_live
                and is_blue_ha_live
                and fib_ok_live_above
                and (t3_fast_cond_live or t3_fast_cond_closed)
                and (not t3_both_down_live)
                and (not t3_both_down_closed)
                and (LIVE_BAR_BUY_TRACKER.get(coin_key) != live_bar_ts)
            )

            if closed_setup or live_yellow_setup:
                is_live_entry = (not closed_setup) and live_yellow_setup
                if hard_red_ha:
                    block_reason = "Zakaz nakupu: cervena HA sviecka"
                elif hard_t3_down:
                    block_reason = "Zakaz nakupu: T3 Fast aj Slow cervene smerom dolu"
                elif bool(SETTINGS.get("require_next_buy_above_fib", True)) and coin_key in LAST_BUY_PRICE_BY_COIN and fib_buy is not None:
                    ref_p = c_live if is_live_entry else c_closed
                    if ref_p <= fib_buy:
                        block_reason = f"Dalsi nakup len nad Fib {fib_buy_lvl} ({fib_buy:.4f})"

                if not block_reason and bool(SETTINGS.get("use_anti_top", True)):
                    chk_o = safe_float(live_bar[1]) if is_live_entry else raw_o
                    chk_c = safe_float(live_bar[4]) if is_live_entry else raw_c
                    chk_h = safe_float(live_bar[2]) if is_live_entry else raw_h
                    chk_l = safe_float(live_bar[3]) if is_live_entry else raw_l
                    chk_t3 = t3_fast_all[idx_l] if is_live_entry else t3_fast_c[idx_c]
                    chk_ha_c = c_live if is_live_entry else c_closed

                    pump_pct = ((chk_c - chk_o) / chk_o * 100.0) if chk_o > 0 else 0.0
                    t3_dist_pct = ((chk_ha_c - chk_t3) / chk_t3 * 100.0) if chk_t3 > 0 else 0.0
                    u_wick = max(0.0, chk_h - max(chk_o, chk_c))
                    c_rng = max(1e-9, chk_h - chk_l)
                    wick_ratio = u_wick / c_rng

                    max_pump = safe_float(SETTINGS.get("max_candle_pump_pct"), 0.9)
                    max_dist = safe_float(SETTINGS.get("max_t3_dist_pct"), 0.7)
                    max_wick = safe_float(SETTINGS.get("max_upper_wick_ratio"), 0.45)
                    if pump_pct > max_pump:
                        block_reason = f"Anti-Top: sviecka +{pump_pct:.2f}% > {max_pump:.2f}%"
                    elif t3_dist_pct > max_dist:
                        block_reason = f"Anti-Top: cena +{t3_dist_pct:.2f}% nad T3 Fast"
                    elif wick_ratio > max_wick:
                        block_reason = f"Anti-Top: horny knot {wick_ratio*100:.0f}% > {max_wick*100:.0f}%"

                if not block_reason:
                    final_buy = True
            else:
                if hard_red_ha and (t3_fast_cond_closed or fib_ok_closed):
                    block_reason = "Zakaz nakupu: cervena HA sviecka"
                elif hard_t3_down and (yellow_cond_closed or fib_ok_closed):
                    block_reason = "Zakaz nakupu: T3 Fast aj Slow cervene smerom dolu"

        if is_red_ha_live:
            ha_lbl = "CERVENA HA"
        elif is_yellow_ha_live:
            ha_lbl = "ZLTA + MODRY LEM"
        elif is_blue_ha_live and has_red_outline_any:
            ha_lbl = "MODRA + CERV. LEM"
        elif is_blue_ha_live:
            ha_lbl = "MODRA HA"
        else:
            ha_lbl = "NEUTRAL"

        t3_dir_txt = "T3 DOLU (R+S)" if t3_both_down_live else ("T3 FAST MODRA" if t3_fast_blue_live else "T3 KLESA")

        if is_in_trade:
            exec_sig = "PREDAT (MODRA+CERV.OBRYS)" if blue_red_outline_exit else f"V POZICII · {t3_dir_txt}"
            status_color = "red" if blue_red_outline_exit else "cyan"
            sig_code = "SELL" if blue_red_outline_exit else "HOLD"
        elif final_buy:
            exec_sig = (f"NAKUP LIVE (ZLTA > {fib_buy_lvl})" if is_live_entry else f"NAKUPIT (T3+ZLTA+{fib_buy_lvl})")
            status_color = "green"
            sig_code = "BUY"
        elif block_reason:
            exec_sig = f"BLOK ({block_reason})"
            status_color = "red"
            sig_code = "BLOK"
        else:
            near_buy = (fib_buy is not None and fib_buy > 0 and abs(c_live - fib_buy) / fib_buy <= 0.015)
            exec_sig = f"PRIPRAVA ({fib_buy_lvl}) · {t3_dir_txt}" if near_buy else f"CAKAJ · {t3_dir_txt}"
            status_color = "yellow" if near_buy else "muted"
            sig_code = "READY" if near_buy else "WAIT"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(c_live, 5),
            "t3_fast": round(t3_fast_all[idx_l], 5),
            "fib_050": round(fib_050, 5) if fib_050 is not None else 0.0,
            "fib_0618": round(fib_0618, 5) if fib_0618 is not None else 0.0,
            "fib_0786": round(fib_0786, 5) if fib_0786 is not None else 0.0,
            "fib_1272": round(fib_1272, 5) if fib_1272 is not None else 0.0,
            "ha_state": ha_lbl,
            "t3_dir": t3_dir_txt,
            "status_color": status_color,
            "exec_signal": exec_sig,
            "signal": sig_code,
            "is_green": final_buy and (not hard_red_ha) and (not hard_t3_down),
            "live_bar_ts": live_bar_ts,
        }

        sell_stage_lbl = "LIVE" if (live_triggered and sell_live_blue_red_enabled) else "UZAVRETA"
        return {
            "buy": False if exit_only_for_active else final_buy,
            "sell": blue_red_outline_exit,
            "sell_reason": f"Modra sviecka s cervenym okrajom/knotom [{sell_stage_lbl}] ({symbol})" if blue_red_outline_exit else "",
            "fib_buy": fib_buy,
            "fib_tp": fib_tp,
            "last_closed_price": safe_float(closed[idx_c][4], c_live),
            "block_reason": block_reason,
            "live_bar_ts": live_bar_ts,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "fib_buy": None, "fib_tp": None, "last_closed_price": 0.0, "block_reason": "", "live_bar_ts": ""}


async def evaluate_bjorgum_fib_strategy(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_bjorgum_fib_strategy_sync, symbol, bar_tf, exit_only_for_active)


async def execute_autonomous_buy(okx_symbol: str, fib_buy: float | None = None, fib_tp: float | None = None, signal_close_price: float = 0.0, live_bar_ts: str = ""):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_BUY_PRICE_BY_COIN
    async with trade_lock:
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0]
        now_ts = time.time()
        max_allowed = int(SETTINGS.get("max_parallel", 1))

        if coin_name in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_allowed:
            return

        LAST_TRADE_TIME[coin_name] = now_ts
        stable_ccy = "USDC"

        free_capital = await fetch_account_capital(stable_ccy)
        budget_cap = safe_float(SETTINGS.get("max_budget_cap"), 1000.0)
        allocated_capital_base = free_capital / max(1, max_allowed)

        if SETTINGS.get("compounding_enabled", False):
            safe_budget = min(allocated_capital_base * 0.98, allocated_capital_base)
        else:
            safe_budget = min(allocated_capital_base * 0.98, budget_cap)

        if safe_budget < 5.0:
            log_event(f"Nedostatok prostriedkov na ucte: {free_capital:.2f} {ACTIVE_BALANCE_CCY}")
            return

        ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={okx_symbol}")
        if ticker_res.get("code") != "0" or not ticker_res.get("data"):
            log_event(f"Nepodarilo sa ziskat cenu pre {okx_symbol}")
            return

        current_price = safe_float(ticker_res["data"][0]["last"])
        if current_price <= 0:
            return

        chk = await evaluate_bjorgum_fib_strategy(okx_symbol, bar_tf=CURRENT_TIMEFRAME.lower())
        sc = MARKET_SCANNER_CACHE.get(coin_name, {})
        if bool(SETTINGS.get("forbid_red_ha_buy", True)) and "CERVENA" in str(sc.get("ha_state", "")):
            log_event(f"Nakup {okx_symbol} zablokovany: HA sviecka je cervena.")
            return
        if bool(SETTINGS.get("forbid_t3_both_down", True)) and "T3 DOLU" in str(sc.get("t3_dir", "")):
            log_event(f"Nakup {okx_symbol} zablokovany: T3 Fast aj Slow idu cerveno smerom dolu.")
            return
        if fib_buy is None:
            fib_buy = chk.get("fib_buy")
        if fib_tp is None:
            fib_tp = chk.get("fib_tp")

        if bool(SETTINGS.get("require_next_buy_above_fib", True)) and fib_buy is not None and fib_buy > 0:
            if current_price <= fib_buy:
                log_event(f"Nakup {okx_symbol} zablokovany: cena {current_price:.4f} nie je nad Fib {fib_buy:.4f}.")
                return

        max_slip_pct = safe_float(SETTINGS.get("max_entry_slip_pct"), 0.35)
        if bool(SETTINGS.get("use_anti_top", True)) and signal_close_price > 0:
            slip_pct = ((current_price - signal_close_price) / signal_close_price) * 100.0
            if slip_pct > max_slip_pct:
                log_event(f"Nakup {okx_symbol} preskoceny: sklz ceny +{slip_pct:.2f}% > {max_slip_pct:.2f}%.")
                return

        raw_amount = safe_budget / current_price
        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
        if not formatted_sz:
            log_event(f"Mnozstvo pre {okx_symbol} nedosahuje minimum burzy minSz ({min_sz})")
            return

        order_body = json.dumps({
            "instId": okx_symbol, "tdMode": "cash", "side": "buy",
            "ordType": "market", "sz": formatted_sz
        })
        order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
        if order_res.get("code") != "0":
            err_msg = order_res.get("msg", "Neznama chyba OKX")
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
            log_event(f"Par {okx_symbol} odmietnuty v Demo rezime ({err_msg}) - pauza {int(DEMO_REJECTED_COOLDOWN_SEC // 60)} min.")
            return

        if live_bar_ts:
            LIVE_BAR_BUY_TRACKER[coin_name] = live_bar_ts

        coin_amount = float(formatted_sz)
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
        fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.5)
        fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None
        fib_tp_val = safe_float(fib_tp, 0.0) if (fib_tp and safe_float(fib_tp, 0.0) > current_price) else None

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "use_fixed_sl": use_fixed_sl,
            "fixed_sl_price": fixed_sl_price,
            "fixed_sl_pct": fixed_sl_pct,
            "fib_buy_level": fib_buy,
            "fib_tp_level": fib_tp_val,
            "fib_1272_locked": False,
            "locked_floor_price": None,
            "be_active": False,
            "ttp_active": False,
            "ttp_stop_price": None,
            "trail_stop_price": None,
            "amount": coin_amount,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "bought_at": get_sk_time_str(),
            "market_pair": okx_symbol,
            "invested_usdc": actual_spent_usdc,
            "entry_fee_usdc": entry_fee_est,
            "est_total_fee_usdc": total_fee_est,
            "gross_pnl_pct": 0.0,
            "gross_pnl_usdc": 0.0,
            "live_pnl_pct": round(init_net_pct, 3),
            "live_pnl_usdc": round(init_net_usdc, 4),
            "tf": CURRENT_TIMEFRAME,
            "source": "AUTO",
        }
        LAST_BUY_PRICE_BY_COIN[coin_name] = current_price
        save_persistent_data()

        tp_info = f" | Fib 1.272 TTP: {fib_tp_val:.4f}" if fib_tp_val else ""
        sl_info = f" | SL: -{fixed_sl_pct}% ({fixed_sl_price:.4f})" if (use_fixed_sl and fixed_sl_price) else ""
        log_event(
            f"NAKUP [Bjorgum+Fib{SETTINGS.get('fib_buy_level', 0.786)}] [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f} {ACTIVE_BALANCE_CCY} | "
            f"Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}{tp_info}{sl_info}",
            persist=True,
        )
        send_telegram_msg(
            f"<b>NAKUP [Bjorgum + Fib {SETTINGS.get('fib_buy_level', 0.786)} · TF: {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>Par:</b> {okx_symbol}\n"
            f"<b>Vstup:</b> {current_price:.4f}\n"
            f"<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}"
            + (f"\n<b>Fib 1.272 Lock/TTP:</b> {fib_tp_val:.4f}" if fib_tp_val else "")
            + (f"\n<b>Fixny SL:</b> -{fixed_sl_pct}% ({fixed_sl_price:.4f})" if (use_fixed_sl and fixed_sl_price) else "")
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


async def close_trade_position(coin: str, reason: str):
    global ACTIVE_TRADES, LAST_TRADE_TIME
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
            curr_p = safe_float(ticker_res["data"][0]["last"]) if ticker_res.get("code") == "0" and ticker_res.get("data") else safe_float(trade.get("current_price"), trade["entry_price"])

            lot_sz = trade.get("lot_sz", 0.01)
            min_sz = trade.get("min_sz", 0.01)
            sell_amount = safe_float(trade["amount"], 0.0)

            real_avail = await fetch_coin_available_balance(coin)
            if real_avail is not None:
                if real_avail < min_sz:
                    log_event(f"Pozicia {symbol} uz nema predajny zostatok na OKX ({real_avail} < {min_sz}) - uvolnujem zo zoznamu.", persist=True)
                    del ACTIVE_TRADES[coin]
                    LAST_TRADE_TIME[coin] = time.time()
                    save_persistent_data()
                    return
                sell_amount = min(sell_amount, real_avail)

            fmt_sz = format_amount(sell_amount, lot_sz, min_sz)
            if not fmt_sz:
                fmt_sz = f"{sell_amount:.4f}"

            order_body = json.dumps({
                "instId": symbol, "tdMode": "cash", "side": "sell",
                "ordType": "market", "sz": fmt_sz
            })
            sell_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            if sell_res.get("code") != "0":
                fail_cnt = int(trade.get("sell_fail_count", 0)) + 1
                trade["sell_fail_count"] = fail_cnt
                trade["sell_retry_after"] = now_ts + 30.0
                if fail_cnt >= 10:
                    log_event(f"Predaj {symbol} zlyhal {fail_cnt}x ({sell_res.get('msg')}) - uvolnujem poziciu.", persist=True)
                    del ACTIVE_TRADES[coin]
                    LAST_TRADE_TIME[coin] = time.time()
                    save_persistent_data()
                else:
                    log_event(f"Predaj {symbol} vratil chybu ({sell_res.get('msg')}) - pokus #{fail_cnt}/10.", persist=True)
                return

            sell_ok = True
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
            )
            LAST_TRADE_TIME[coin] = time.time()
            log_event(f"{result_square} Uzavreta pozicia ({reason}) pre {symbol} | Cisty PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)", persist=False)
            send_telegram_msg(
                f"{result_square} <b>UZAVRETA POZICIA ({reason})</b>\n"
                f"<b>Par:</b> {symbol}\n"
                f"<b>Cisty PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)"
            )
        except Exception as e:
            log_event(f"Chyba pri zatvarani {symbol}: {e}")
        finally:
            if sell_ok and coin in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin]
                save_persistent_data()


async def positions_exit_monitor_loop():
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(3)
    while True:
        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                CURRENT_STAGE = f"STAV: Bot aktivny ({CURRENT_TIMEFRAME} · Bjorgum + TV Fib 0.50/0.618/0.786/1.272 · Max {SETTINGS.get('max_parallel', 4)}x). Cakam na signal..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
            await asyncio.sleep(4)
            continue

        try:
            tf_str = CURRENT_TIMEFRAME.lower()
            use_be = bool(SETTINGS.get("use_breakeven", True))
            be_trig = safe_float(SETTINGS.get("be_trigger_pct"), 1.2)
            use_ts = bool(SETTINGS.get("use_trailing", True))
            ts_pct = safe_float(SETTINGS.get("trail_pct"), 1.5)
            use_ttp = bool(SETTINGS.get("use_trailing_tp", True))
            ttp_cb = safe_float(SETTINGS.get("ttp_callback_pct"), 0.4)
            lock_1272 = bool(SETTINGS.get("lock_at_fib_1272", True))

            for coin in list(ACTIVE_TRADES.keys()):
                if coin not in ACTIVE_TRADES:
                    continue
                trade = ACTIVE_TRADES[coin]
                symbol = trade["market_pair"]

                ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
                current_price = safe_float(ticker_res["data"][0]["last"]) if ticker_res.get("code") == "0" and ticker_res.get("data") else safe_float(trade.get("current_price"), trade["entry_price"])
                if current_price <= 0 or coin not in ACTIVE_TRADES:
                    continue

                trade["current_price"] = current_price
                entry_p = safe_float(trade["entry_price"], current_price)
                highest_p = max(safe_float(trade.get("highest_price"), entry_p), current_price)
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

                use_fixed_sl_now = bool(SETTINGS.get("use_fixed_sl", False))
                fixed_sl_pct_now = safe_float(SETTINGS.get("fixed_sl_pct"), 1.5)
                fixed_sl_price_now = entry_p * (1.0 - (fixed_sl_pct_now / 100.0))
                trade["use_fixed_sl"] = use_fixed_sl_now
                trade["fixed_sl_pct"] = fixed_sl_pct_now
                trade["fixed_sl_price"] = fixed_sl_price_now

                fib_tp_lvl_price = safe_float(trade.get("fib_tp_level"), 0.0)
                if lock_1272 and fib_tp_lvl_price > entry_p and current_price >= fib_tp_lvl_price:
                    if not trade.get("fib_1272_locked", False):
                        trade["fib_1272_locked"] = True
                        trade["locked_floor_price"] = fib_tp_lvl_price
                        log_event(f"Fib 1.272 dosiahnute pre {symbol} ({fib_tp_lvl_price:.4f}) -> zisk uzamknuty a aktivovany TTP!")
                    if use_ttp:
                        trade["ttp_active"] = True

                if use_ttp and trade.get("ttp_active", False):
                    raw_ttp_stop = highest_p * (1.0 - (ttp_cb / 100.0))
                    floor_p = safe_float(trade.get("locked_floor_price"), 0.0) if trade.get("fib_1272_locked", False) else 0.0
                    ttp_stop = max(raw_ttp_stop, floor_p)
                    trade["ttp_stop_price"] = ttp_stop
                    if current_price <= ttp_stop:
                        await close_trade_position(coin, f"Trailing TP (uzamknute Fib 1.272 / callback -{ttp_cb}%)")
                        continue

                if use_be and not trade.get("be_active", False):
                    if current_price >= entry_p * (1.0 + (be_trig / 100.0)):
                        trade["be_active"] = True
                        log_event(f"Break-Even aktivovany pre {symbol} pri +{pnl_pct:.2f}%.")

                if use_be and trade.get("be_active", False) and current_price <= entry_p and not trade.get("fib_1272_locked", False):
                    await close_trade_position(coin, "Break-Even Exit (ochrana vstupu)")
                    continue

                if use_fixed_sl_now and current_price <= fixed_sl_price_now:
                    await close_trade_position(coin, f"Fixny Stop-Loss (-{fixed_sl_pct_now}%)")
                    continue

                if use_ts and highest_p > entry_p:
                    ts_stop = highest_p * (1.0 - (ts_pct / 100.0))
                    if use_be and trade.get("be_active", False):
                        ts_stop = max(ts_stop, entry_p)
                    if trade.get("fib_1272_locked", False) and safe_float(trade.get("locked_floor_price"), 0.0) > 0:
                        ts_stop = max(ts_stop, safe_float(trade.get("locked_floor_price"), 0.0))
                    trade["trail_stop_price"] = ts_stop
                    if current_price <= ts_stop:
                        await close_trade_position(coin, f"Trailing Stop (-{ts_pct}% z maxima)")
                        continue
                else:
                    trade["trail_stop_price"] = None

                sig = await evaluate_bjorgum_fib_strategy(symbol, bar_tf=tf_str, exit_only_for_active=True)
                if sig.get("sell", False):
                    sell_rsn = sig.get("sell_reason") or "Modra sviecka s cervenym okrajom/knotom"
                    log_event(f"SIGNAL PREDAJA [{symbol}]: {sell_rsn} -> odosielam okamzity predaj.")
                    await close_trade_position(coin, sell_rsn)
                    continue

                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%)"
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(4)


async def autonomous_scanner_loop():
    global IS_SIDEWAYS_MARKET, MARKET_REGIME, LAST_SIDEWAYS_ALERT_TS
    await asyncio.sleep(3)
    log_event(f"Autonomny skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov (Bjorgum + TV Fib 0.50/0.618/0.786/1.272).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 1))

            regime_now, sideways_now = await get_market_regime_and_sideways(tf_str)
            MARKET_REGIME = regime_now
            IS_SIDEWAYS_MARKET = sideways_now

            can_buy_now = IS_BOT_ACTIVE and (len(ACTIVE_TRADES) < max_allowed) and (await check_btc_health())

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue
                coin_name = symbol.split("-")[0]
                now_ts = time.time()
                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    continue

                sig = await evaluate_bjorgum_fib_strategy(symbol, bar_tf=tf_str, exit_only_for_active=False)
                update_shadow_trades_from_scanner()

                if not can_buy_now or len(ACTIVE_TRADES) >= max_allowed or coin_name in ACTIVE_TRADES:
                    await asyncio.sleep(0.2)
                    continue

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 120)):
                    continue

                if sig.get("buy", False):
                    await execute_autonomous_buy(
                        symbol,
                        fib_buy=sig.get("fib_buy"),
                        fib_tp=sig.get("fib_tp"),
                        signal_close_price=safe_float(sig.get("last_closed_price"), 0.0),
                        live_bar_ts=str(sig.get("live_bar_ts") or ""),
                    )
                elif sig.get("block_reason"):
                    log_block_throttled(symbol, sig["block_reason"], cooldown_sec=180.0)

                await asyncio.sleep(0.25)
            await scan_top_gainers_ai(tf_str)
        except Exception as e:
            log_event(f"Chyba v autonomnom skeneri: {e}")
        await asyncio.sleep(10)


async def top_symbols_updater_loop():
    while True:
        try:
            await update_top_liquid_symbols()
        except Exception as e:
            log_event(f"Chyba v slucke top symbolov: {e}")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global MARKET_REGIME, IS_SIDEWAYS_MARKET
    load_persistent_data()
    if ACTIVE_TRADES:
        log_event(f"Obnovenych {len(ACTIVE_TRADES)} otvorenych pozicii z pamate: {', '.join(ACTIVE_TRADES.keys())}", persist=True)
    await update_top_liquid_symbols()
    regime_now, sideways_now = await get_market_regime_and_sideways(CURRENT_TIMEFRAME.lower())
    MARKET_REGIME = regime_now
    IS_SIDEWAYS_MARKET = sideways_now
    log_event(
        f"Autonomny APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · Bjorgum T3 + TV Fib 0.50/0.618/0.786/1.272) spusteny | Stav: {STATE_FILE}",
        persist=True,
    )
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · Bjorgum + TV Fib 0.50/0.618/0.786/1.272) pripraveny!")
    try:
        yield
    finally:
        save_persistent_data()
        for task in (monitor_task, scanner_task, updater_task):
            task.cancel()
        await asyncio.gather(monitor_task, scanner_task, updater_task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


def get_strategy_settings_dict() -> dict:
    return {k: v for k, v in SETTINGS.items()}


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
    log_event(f"Prepinal bota: {status_str.upper()}", persist=True)
    send_telegram_msg(f"Zmena stavu: Bot je teraz {status_str.upper()}.")
    return JSONResponse({"status": "success", "is_bot_active": IS_BOT_ACTIVE})


@app.post("/api/toggle-btc-filter")
async def toggle_btc_filter():
    SETTINGS["use_btc_filter"] = not SETTINGS.get("use_btc_filter", False)
    status_str = "zapnuty" if SETTINGS["use_btc_filter"] else "vypnuty"
    log_event(f"BTC filter: {status_str.upper()}", persist=True)
    return JSONResponse({"status": "success", "use_btc_filter": SETTINGS["use_btc_filter"]})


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
    global CURRENT_TIMEFRAME, MARKET_SCANNER_CACHE, MARKET_REGIME, IS_SIDEWAYS_MARKET, LIVE_BAR_BUY_TRACKER
    tf_lower = tf_val.lower()
    if tf_lower in ALLOWED_TIMEFRAMES:
        CURRENT_TIMEFRAME = tf_val.upper()
        MARKET_SCANNER_CACHE.clear()
        LIVE_BAR_BUY_TRACKER.clear()
        regime_now, sideways_now = await get_market_regime_and_sideways(tf_lower)
        MARKET_REGIME = regime_now
        IS_SIDEWAYS_MARKET = sideways_now
        log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME}", persist=True)
        return JSONResponse({"status": "success", "tf": CURRENT_TIMEFRAME, "market_regime": regime_now})
    return JSONResponse({"status": "error", "message": "Neplatny casovy ramec."})


@app.post("/api/toggle-shadow")
async def toggle_shadow():
    global SHADOW_MODE_ENABLED
    SHADOW_MODE_ENABLED = not SHADOW_MODE_ENABLED
    state_txt = "ZAPNUTY" if SHADOW_MODE_ENABLED else "VYPNUTY"
    log_event(f"Shadow ( imaginarny ) rezim: {state_txt}", persist=True)
    return JSONResponse({"status": "success", "shadow_mode": SHADOW_MODE_ENABLED})


@app.post("/api/scan-top-gainers")
async def api_scan_top_gainers():
    pick = await scan_top_gainers_ai(CURRENT_TIMEFRAME.lower())
    return JSONResponse({"status": "success", "pick": pick, "top_gainers": TOP_GAINER_SCANNER_CACHE})


@app.post("/api/clear-stuck-trades")
async def api_clear_stuck_trades():
    async with trade_lock:
        cnt = len(ACTIVE_TRADES)
        ACTIVE_TRADES.clear()
        SHADOW_TRADES.clear()
        save_persistent_data()
        log_event(f"Vycistene zaseknute otvorene pozicie ({cnt}x).", persist=True)
        return JSONResponse({"status": "success", "cleared": cnt})


@app.post("/api/clear-history")
async def api_clear_history():
    async with trade_lock:
        cnt = len(CLOSED_TRADES_HISTORY)
        CLOSED_TRADES_HISTORY.clear()
        SHADOW_HISTORY.clear()
        save_persistent_data()
        log_event(f"Vycistena historia obchodov ({cnt} zaznamov).", persist=True)
        return JSONResponse({"status": "success", "cleared": cnt})


@app.post("/api/clear-logs")
async def api_clear_logs():
    global LAST_LOG_PRUNE_STR
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_LOG_PRUNE_STR = get_sk_time_str()
    log_event("Systemove logy precistene.", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/update-strategy-settings")
async def update_strategy_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        p = await request.json()
        SETTINGS["t3_fast_len"] = max(1, min(100, int(p.get("t3_fast_len", SETTINGS["t3_fast_len"]))))
        SETTINGS["t3_slow_len"] = max(1, min(100, int(p.get("t3_slow_len", SETTINGS["t3_slow_len"]))))
        SETTINGS["t3_alpha"] = max(0.05, min(0.99, float(p.get("t3_alpha", SETTINGS["t3_alpha"]))))
        SETTINGS["forbid_red_ha_buy"] = bool(p.get("forbid_red_ha_buy", SETTINGS["forbid_red_ha_buy"]))
        SETTINGS["forbid_t3_both_down"] = bool(p.get("forbid_t3_both_down", SETTINGS["forbid_t3_both_down"]))
        SETTINGS["require_yellow_ha_buy"] = bool(p.get("require_yellow_ha_buy", SETTINGS["require_yellow_ha_buy"]))
        SETTINGS["allow_live_yellow_buy"] = bool(p.get("allow_live_yellow_buy", SETTINGS["allow_live_yellow_buy"]))
        SETTINGS["require_t3_fast_flip_blue"] = bool(p.get("require_t3_fast_flip_blue", SETTINGS["require_t3_fast_flip_blue"]))
        SETTINGS["sell_on_blue_red_outline_candle"] = bool(p.get("sell_on_blue_red_outline_candle", SETTINGS["sell_on_blue_red_outline_candle"]))
        SETTINGS["sell_on_live_blue_red_outline"] = bool(p.get("sell_on_live_blue_red_outline", SETTINGS["sell_on_live_blue_red_outline"]))
        SETTINGS["blue_red_wick_ratio_min"] = max(0.01, min(0.90, float(p.get("blue_red_wick_ratio_min", SETTINGS["blue_red_wick_ratio_min"]))))
        SETTINGS["blue_red_require_t3_or_rev"] = bool(p.get("blue_red_require_t3_or_rev", SETTINGS["blue_red_require_t3_or_rev"]))

        SETTINGS["fib_pivot_len"] = max(1, min(10, int(p.get("fib_pivot_len", SETTINGS["fib_pivot_len"]))))
        SETTINGS["show_1272"] = bool(p.get("show_1272", SETTINGS["show_1272"]))
        SETTINGS["show_050"] = bool(p.get("show_050", SETTINGS["show_050"]))
        SETTINGS["show_0618"] = bool(p.get("show_0618", SETTINGS["show_0618"]))
        SETTINGS["show_0786"] = bool(p.get("show_0786", SETTINGS["show_0786"]))
        SETTINGS["fib_buy_level"] = max(0.1, min(1.0, float(p.get("fib_buy_level", SETTINGS["fib_buy_level"]))))
        SETTINGS["fib_tp_level"] = max(1.01, min(5.0, float(p.get("fib_tp_level", SETTINGS["fib_tp_level"]))))
        SETTINGS["require_fib_buy_cross"] = bool(p.get("require_fib_buy_cross", SETTINGS["require_fib_buy_cross"]))
        SETTINGS["require_next_buy_above_fib"] = bool(p.get("require_next_buy_above_fib", SETTINGS["require_next_buy_above_fib"]))
        SETTINGS["lock_at_fib_1272"] = bool(p.get("lock_at_fib_1272", SETTINGS["lock_at_fib_1272"]))

        SETTINGS["use_fixed_sl"] = bool(p.get("use_fixed_sl", SETTINGS["use_fixed_sl"]))
        SETTINGS["fixed_sl_pct"] = max(0.1, min(50.0, float(p.get("fixed_sl_pct", SETTINGS["fixed_sl_pct"]))))
        SETTINGS["use_trailing"] = bool(p.get("use_trailing", SETTINGS["use_trailing"]))
        SETTINGS["trail_pct"] = max(0.1, min(50.0, float(p.get("trail_pct", SETTINGS["trail_pct"]))))
        SETTINGS["use_breakeven"] = bool(p.get("use_breakeven", SETTINGS["use_breakeven"]))
        SETTINGS["be_trigger_pct"] = max(0.05, min(50.0, float(p.get("be_trigger_pct", SETTINGS["be_trigger_pct"]))))
        SETTINGS["use_trailing_tp"] = bool(p.get("use_trailing_tp", SETTINGS["use_trailing_tp"]))
        SETTINGS["ttp_callback_pct"] = max(0.05, min(50.0, float(p.get("ttp_callback_pct", SETTINGS["ttp_callback_pct"]))))

        SETTINGS["use_anti_top"] = bool(p.get("use_anti_top", SETTINGS["use_anti_top"]))
        SETTINGS["max_candle_pump_pct"] = max(0.1, min(10.0, float(p.get("max_candle_pump_pct", SETTINGS["max_candle_pump_pct"]))))
        SETTINGS["max_t3_dist_pct"] = max(0.1, min(10.0, float(p.get("max_t3_dist_pct", SETTINGS["max_t3_dist_pct"]))))
        SETTINGS["max_upper_wick_ratio"] = max(0.1, min(0.95, float(p.get("max_upper_wick_ratio", SETTINGS["max_upper_wick_ratio"]))))
        SETTINGS["max_entry_slip_pct"] = max(0.05, min(5.0, float(p.get("max_entry_slip_pct", SETTINGS["max_entry_slip_pct"]))))

        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))

        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event("Nastavenia Bjorgum & Fibonacci aktualizovane.", persist=True)
        return JSONResponse({"status": "success", "settings": get_strategy_settings_dict()})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/manual-buy/{coin}")
async def manual_buy(coin: str):
    global ACTIVE_TRADES, LAST_TRADE_TIME, LAST_BUY_PRICE_BY_COIN
    async with trade_lock:
        try:
            if not IS_BOT_ACTIVE:
                return JSONResponse({"status": "error", "message": "Bot je pozastaveny."})
            coin_upper = coin.upper().strip()
            max_allowed = int(SETTINGS.get("max_parallel", 1))
            if len(ACTIVE_TRADES) >= max_allowed or coin_upper in ACTIVE_TRADES:
                return JSONResponse({"status": "error", "message": "Dosiahnuty limit paralelnych pozicii alebo pozicia uz existuje."})
            okx_symbol = f"{coin_upper}-USDC"
            if okx_symbol in EXCLUDED_SYMBOLS:
                return JSONResponse({"status": "error", "message": f"Par {okx_symbol} je vyluceny."})

            free_capital = await fetch_account_capital("USDC")
            budget_cap = safe_float(SETTINGS.get("max_budget_cap"), 1000.0)
            allocated_capital_base = free_capital / max(1, max_allowed)
            safe_budget = min(allocated_capital_base * 0.98, allocated_capital_base if SETTINGS.get("compounding_enabled", False) else budget_cap)
            if safe_budget < 5.0:
                return JSONResponse({"status": "error", "message": "Nedostatok prostriedkov."})

            ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={okx_symbol}")
            if ticker_res.get("code") != "0" or not ticker_res.get("data"):
                return JSONResponse({"status": "error", "message": f"Nepodarilo sa ziskat cenu pre {okx_symbol}"})

            current_price = safe_float(ticker_res["data"][0]["last"])
            raw_amount = safe_budget / current_price
            lot_sz, min_sz = await get_instrument_rules(okx_symbol)
            formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
            if not formatted_sz:
                return JSONResponse({"status": "error", "message": f"Mnozstvo pod minimom minSz ({min_sz})"})

            order_body = json.dumps({"instId": okx_symbol, "tdMode": "cash", "side": "buy", "ordType": "market", "sz": formatted_sz})
            order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            if order_res.get("code") != "0":
                return JSONResponse({"status": "error", "message": f"OKX odmietlo prikaz ({order_res.get('msg')})"})

            coin_amount = float(formatted_sz)
            actual_spent_usdc = coin_amount * current_price
            entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
            use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
            fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.5)
            fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None

            ACTIVE_TRADES[coin_upper] = {
                "entry_price": current_price,
                "current_price": current_price,
                "highest_price": current_price,
                "use_fixed_sl": use_fixed_sl,
                "fixed_sl_price": fixed_sl_price,
                "fixed_sl_pct": fixed_sl_pct,
                "fib_buy_level": None,
                "fib_tp_level": None,
                "fib_1272_locked": False,
                "locked_floor_price": None,
                "be_active": False,
                "ttp_active": False,
                "ttp_stop_price": None,
                "trail_stop_price": None,
                "amount": coin_amount,
                "lot_sz": lot_sz,
                "min_sz": min_sz,
                "bought_at": get_sk_time_str(),
                "market_pair": okx_symbol,
                "invested_usdc": actual_spent_usdc,
                "entry_fee_usdc": entry_fee_est,
                "est_total_fee_usdc": total_fee_est,
                "gross_pnl_pct": 0.0,
                "gross_pnl_usdc": 0.0,
                "live_pnl_pct": round((-total_fee_est / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0, 3),
                "live_pnl_usdc": round(-total_fee_est, 4),
                "tf": CURRENT_TIMEFRAME,
                "source": "MANUAL",
            }
            LAST_BUY_PRICE_BY_COIN[coin_upper] = current_price
            save_persistent_data()
            log_event(f"Manualny nakup [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f}", persist=True)
            return JSONResponse({"status": "success", "symbol": okx_symbol})
        except Exception as e:
            return JSONResponse({"status": "error", "message": str(e)})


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

HTML_TEMPLATE_CONTENT = r"""<!DOCTYPE html>
<html lang="sk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>APEX BJORGUM + FIBONACCI BOT</title>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-void: #02040a;
            --bg-panel: rgba(7, 12, 24, 0.88);
            --bg-elevated: rgba(12, 20, 38, 0.94);
            --bg-input: rgba(4, 8, 17, 0.92);
            --border-subtle: rgba(56, 189, 248, 0.16);
            --border-strong: rgba(56, 189, 248, 0.36);
            --text-primary: #f1f5f9;
            --text-secondary: #94a3b8;
            --text-muted: #64748b;
            --accent-white: #ffffff;
            --accent-emerald: #10b981;
            --accent-emerald-dim: rgba(16, 185, 129, 0.16);
            --accent-crimson: #f43f5e;
            --accent-crimson-dim: rgba(244, 63, 94, 0.16);
            --accent-amber: #f59e0b;
            --accent-amber-dim: rgba(245, 158, 11, 0.16);
            --accent-cyan: #22d3ee;
            --accent-cyan-dim: rgba(34, 211, 238, 0.16);
            --font-sans: "Inter", -apple-system, BlinkMacSystemFont, sans-serif;
            --font-mono: "JetBrains Mono", monospace;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html, body {
            background-color: var(--bg-void);
            color: var(--text-primary);
            font-family: var(--font-sans);
            min-height: 100vh;
            padding: 16px 20px 40px;
        }
        .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
        .container { max-width: 1440px; width: 100%; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
        .quantum-panel { background: var(--bg-panel); border: 1px solid var(--border-subtle); border-radius: 10px; overflow: hidden; }
        .desk-header { padding: 14px 18px; display: flex; flex-direction: column; gap: 12px; }
        .header-top { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 14px; }
        .brand h1 { font-size: 1.15rem; font-weight: 800; color: var(--accent-white); font-family: var(--font-mono); }
        .telemetry-strip { display: flex; flex-wrap: wrap; gap: 8px 14px; margin-top: 8px; font-size: 0.7rem; color: var(--text-secondary); font-family: var(--font-mono); }
        .telemetry-val { color: var(--accent-amber); font-weight: 600; }
        .telemetry-val-cyan { color: var(--accent-cyan); font-weight: 600; }
        .header-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
        .btn {
            background: var(--bg-input); border: 1px solid var(--border-subtle); color: var(--text-primary);
            padding: 6px 11px; font-size: 0.68rem; font-weight: 600; font-family: var(--font-mono);
            cursor: pointer; border-radius: 6px; transition: all 0.15s ease; text-transform: uppercase;
        }
        .btn:hover { border-color: var(--accent-cyan); color: var(--accent-white); }
        .btn-on { border-color: rgba(16, 185, 129, 0.55); color: var(--accent-emerald); background: var(--accent-emerald-dim); }
        .btn-off { border-color: rgba(100, 116, 139, 0.35); color: var(--text-muted); }
        .btn-active-pill { border-color: var(--accent-cyan) !important; color: #041018 !important; background: var(--accent-cyan) !important; font-weight: 800 !important; }
        .btn-sell { background: #e11d48; color: #fff; font-weight: 700; border-color: rgba(244, 63, 94, 0.6); }
        .btn-sell:disabled { opacity: 0.3; cursor: not-allowed; }
        .btn-mini { padding: 4px 8px; font-size: 0.65rem; }
        .custom-buy-box { display: inline-flex; align-items: center; gap: 4px; border: 1px solid var(--border-strong); padding: 2px 4px 2px 8px; border-radius: 6px; background: var(--bg-input); }
        .custom-buy-input { background: transparent; border: none; color: var(--accent-white); font-family: var(--font-mono); font-size: 0.68rem; width: 60px; outline: none; text-transform: uppercase; }
        .control-ribbon { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding-top: 10px; border-top: 1px solid var(--border-subtle); }
        .ribbon-group { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
        .ribbon-label { font-size: 0.62rem; font-weight: 700; text-transform: uppercase; color: var(--text-muted); margin-right: 4px; font-family: var(--font-mono); }
        .status-bar { padding: 9px 14px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; font-family: var(--font-mono); font-size: 0.72rem; }
        .stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
        .stat-card { padding: 13px 16px; }
        .stat-label { font-size: 0.64rem; font-weight: 700; color: var(--text-secondary); text-transform: uppercase; }
        .stat-value { font-family: var(--font-mono); font-size: 1.25rem; font-weight: 700; color: var(--accent-white); margin-top: 5px; }
        .stat-sub { font-family: var(--font-mono); font-size: 0.64rem; color: var(--text-muted); margin-top: 4px; }
        .settings-panel { padding: 14px 16px; display: flex; flex-direction: column; gap: 12px; }
        .settings-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
        .settings-group { background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 7px; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px; }
        .settings-group-title { font-family: var(--font-mono); font-size: 0.66rem; font-weight: 700; color: var(--accent-cyan); text-transform: uppercase; border-bottom: 1px solid var(--border-subtle); padding-bottom: 6px; }
        .setting-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.72rem; color: var(--text-secondary); }
        .setting-input { background: #070d1b; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); border-radius: 5px; padding: 4px 7px; font-size: 0.68rem; width: 76px; text-align: right; }
        .setting-checkbox { width: 15px; height: 15px; accent-color: var(--accent-cyan); cursor: pointer; }
        .settings-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; border-top: 1px solid var(--border-subtle); padding-top: 11px; }
        .section-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
        .section-title { font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-secondary); font-family: var(--font-mono); }
        .table-scroll { max-height: 260px; overflow-y: auto; }
        table { width: 100%; border-collapse: collapse; text-align: left; font-family: var(--font-mono); font-size: 0.7rem; }
        th { color: var(--text-muted); padding: 9px 11px; border-bottom: 1px solid var(--border-subtle); font-size: 0.62rem; text-transform: uppercase; background: rgba(10, 17, 34, 0.96); position: sticky; top: 0; }
        td { padding: 9px 11px; border-bottom: 1px solid rgba(56, 189, 248, 0.08); }
        .logs-box { padding: 11px 14px; height: 210px; overflow-y: auto; font-family: var(--font-mono); font-size: 0.69rem; color: var(--text-secondary); display: flex; flex-direction: column; gap: 4px; }
        .badge { display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 0.63rem; font-weight: 700; }
        .badge-green { background: var(--accent-emerald-dim); color: var(--accent-emerald); border: 1px solid rgba(16, 185, 129, 0.45); }
        .badge-red { background: var(--accent-crimson-dim); color: var(--accent-crimson); border: 1px solid rgba(244, 63, 94, 0.45); }
        .badge-yellow { background: var(--accent-amber-dim); color: var(--accent-amber); border: 1px solid rgba(245, 158, 11, 0.45); }
        .badge-cyan { background: var(--accent-cyan-dim); color: var(--accent-cyan); border: 1px solid rgba(34, 211, 238, 0.45); }
        .badge-muted { background: rgba(100, 116, 139, 0.14); color: var(--text-secondary); border: 1px solid rgba(100, 116, 139, 0.3); }
        .row-green { background: rgba(16, 185, 129, 0.06); }
        .row-red { background: rgba(244, 63, 94, 0.05); }
        .row-yellow { background: rgba(245, 158, 11, 0.05); }
        .row-cyan { background: rgba(34, 211, 238, 0.05); }
        .text-green { color: var(--accent-emerald); font-weight: 700; }
        .text-red { color: var(--accent-crimson); font-weight: 700; }
        .text-yellow { color: var(--accent-amber); font-weight: 700; }
        .text-cyan { color: var(--accent-cyan); font-weight: 700; }
        .toast-container { position: fixed; right: 18px; bottom: 18px; display: flex; flex-direction: column; gap: 8px; z-index: 1000; }
        .toast { background: #091226; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); font-size: 0.68rem; padding: 9px 13px; border-radius: 6px; }
        @media (max-width: 1100px) { .settings-grid, .stats-grid { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 680px) { .settings-grid, .stats-grid { grid-template-columns: 1fr; } }
    </style>
</head>
<body>
    <div class="container">
        <header class="quantum-panel desk-header">
            <div class="header-top">
                <div class="brand">
                    <h1>APEX BJORGUM + FIBONACCI BOT</h1>
                    <div class="telemetry-strip">
                        <span>Zostatok: <b id="header-balance" class="telemetry-val">-- USDC</b></span>
                        <span>TF: <b id="header-tf" class="telemetry-val">{{ CURRENT_TIMEFRAME }}</b></span>
                        <span>Paralelne: <b id="header-parallel" class="telemetry-val-cyan">{{ SETTINGS.max_parallel }}x</b></span>
                        <span>Fib Vstup / TP: <b id="header-fib" class="telemetry-val-cyan">{{ SETTINGS.fib_buy_level }} / {{ SETTINGS.fib_tp_level }}</b></span>
                        <span>T3 Fast/Slow: <b id="header-t3" class="telemetry-val">{{ SETTINGS.t3_fast_len }} / {{ SETTINGS.t3_slow_len }}</b></span>
                    </div>
                </div>
                <div class="header-actions">
                    <div class="custom-buy-box">
                        <input type="text" id="custom-coin" class="custom-buy-input" placeholder="SOL">
                        <button class="btn btn-on btn-mini" onclick="manualBuyCustom()">BUY</button>
                    </div>
                    <button id="shadow-btn" class="btn btn-off" onclick="toggleShadow()">SHADOW: OFF</button>
                    <button id="compounding-btn" class="btn {% if SETTINGS.compounding_enabled %}btn-active-pill{% endif %}" onclick="toggleCompounding()">COMPOUND: {% if SETTINGS.compounding_enabled %}ON{% else %}OFF{% endif %}</button>
                    <button id="btc-btn" class="btn {% if SETTINGS.use_btc_filter %}btn-on{% else %}btn-off{% endif %}" onclick="toggleBtcFilter()">BTC: {% if SETTINGS.use_btc_filter %}ON{% else %}OFF{% endif %}</button>
                    <button id="bot-btn" class="btn {% if IS_BOT_ACTIVE %}btn-on{% else %}btn-off{% endif %}" onclick="toggleBot()">{% if IS_BOT_ACTIVE %}ACTIVE{% else %}PAUSED{% endif %}</button>
                    <button id="sell-btn" class="btn btn-sell" onclick="sellNow()" disabled>SELL ALL</button>
                </div>
            </div>
            <div class="control-ribbon">
                <div class="ribbon-group">
                    <span class="ribbon-label">TF</span>
                    <button class="tf-btn btn btn-mini" data-tf="3M" onclick="setTf("3m")">3M</button>
                    <button class="tf-btn btn btn-mini" data-tf="5M" onclick="setTf("5m")">5M</button>
                    <button class="tf-btn btn btn-mini" data-tf="8M" onclick="setTf("8m")">8M</button>
                    <button class="tf-btn btn btn-mini" data-tf="15M" onclick="setTf("15m")">15M</button>
                    <button class="tf-btn btn btn-mini" data-tf="30M" onclick="setTf("30m")">30M</button>
                    <button class="tf-btn btn btn-mini" data-tf="1H" onclick="setTf("1h")">1H</button>
                    <button class="tf-btn btn btn-mini" data-tf="4H" onclick="setTf("4h")">4H</button>
                </div>
                <div class="ribbon-group">
                    <span class="ribbon-label">Paralelne</span>
                    <button class="parallel-btn btn btn-mini" data-val="1" onclick="setParallel(1)">1x</button>
                    <button class="parallel-btn btn btn-mini" data-val="2" onclick="setParallel(2)">2x</button>
                    <button class="parallel-btn btn btn-mini" data-val="3" onclick="setParallel(3)">3x</button>
                    <button class="parallel-btn btn btn-mini" data-val="4" onclick="setParallel(4)">4x</button>
                </div>
                <div class="ribbon-group">
                    <span class="ribbon-label">Rozpocet</span>
                    <button class="budget-btn btn btn-mini" data-val="500" onclick="setBudget(500)">500</button>
                    <button class="budget-btn btn btn-mini" data-val="1000" onclick="setBudget(1000)">1K</button>
                    <button class="budget-btn btn btn-mini" data-val="2000" onclick="setBudget(2000)">2K</button>
                    <button class="budget-btn btn btn-mini" data-val="5000" onclick="setBudget(5000)">5K</button>
                </div>
            </div>
        </header>

        <div class="quantum-panel status-bar">
            <span id="current-stage" class="text-yellow">{{ CURRENT_STAGE }}</span>
            <span id="last-update-tag" class="text-muted">Aktualizacia: --:--:--</span>
        </div>

        <section class="stats-grid">
            <div class="quantum-panel stat-card"><div class="stat-label">Win Rate</div><div class="stat-value" id="stat-winrate">0.0%</div><div class="stat-sub">Uspesnost obchodov</div></div>
            <div class="quantum-panel stat-card"><div class="stat-label">Total Trades</div><div class="stat-value" id="stat-trades">0</div><div class="stat-sub">Uzavrete pozicie</div></div>
            <div class="quantum-panel stat-card"><div class="stat-label">Win / Loss</div><div class="stat-value" id="stat-winloss">0W / 0L</div><div class="stat-sub">Zisk vs. strata</div></div>
            <div class="quantum-panel stat-card"><div class="stat-label">Net PnL</div><div class="stat-value" id="stat-pnl">+0.00 $</div><div class="stat-sub" id="stat-pnl-sub">Hruby: +0.00 $ | Poplatky: -0.00 $</div></div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Nastavenia Bjorgum &amp; Fibonacci indikatorov a vystupov</span></div>
            <div class="quantum-panel settings-panel">
                <div class="settings-grid">
                    <div class="settings-group">
                        <div class="settings-group-title">1. Bjorgum T3 &amp; HA Nákup</div>
                        <div class="setting-row"><label for="s-t3-fast">T3 Fast dlzka</label><input type="number" id="s-t3-fast" class="setting-input" value="{{ SETTINGS.t3_fast_len }}"></div>
                        <div class="setting-row"><label for="s-t3-slow">T3 Slow dlzka</label><input type="number" id="s-t3-slow" class="setting-input" value="{{ SETTINGS.t3_slow_len }}"></div>
                        <div class="setting-row"><label for="s-t3-alpha">T3 Alpha</label><input type="number" id="s-t3-alpha" class="setting-input" step="0.05" value="{{ SETTINGS.t3_alpha }}"></div>
                        <div class="setting-row"><label for="s-t3-flip">T3 Fast zmena cervena -&gt; modra</label><input type="checkbox" id="s-t3-flip" class="setting-checkbox" {% if SETTINGS.require_t3_fast_flip_blue %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-t3-both-down">Zakaz ked T3 Fast+Slow dolu</label><input type="checkbox" id="s-t3-both-down" class="setting-checkbox" {% if SETTINGS.forbid_t3_both_down %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ha-yellow">HA zlta s modrym lemom</label><input type="checkbox" id="s-ha-yellow" class="setting-checkbox" {% if SETTINGS.require_yellow_ha_buy %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-live-yellow">Kup pocas zivej zltej (&gt; Fib)</label><input type="checkbox" id="s-live-yellow" class="setting-checkbox" {% if SETTINGS.allow_live_yellow_buy %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-no-red-ha">Zakaz kupy na cervenej HA</label><input type="checkbox" id="s-no-red-ha" class="setting-checkbox" {% if SETTINGS.forbid_red_ha_buy %}checked{% endif %}></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">2. Fibonacci Hladiny (0.50 / 0.618 / 0.786 / 1.272)</div>
                        <div class="setting-row"><label for="s-fib-pivot">Pivot dlzka</label><input type="number" id="s-fib-pivot" class="setting-input" value="{{ SETTINGS.fib_pivot_len }}"></div>
                        <div class="setting-row"><label for="s-show-1272">Fib 1.272</label><input type="checkbox" id="s-show-1272" class="setting-checkbox" {% if SETTINGS.show_1272 %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-show-050">Fib 0.50</label><input type="checkbox" id="s-show-050" class="setting-checkbox" {% if SETTINGS.show_050 %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-show-0618">Fib 0.618</label><input type="checkbox" id="s-show-0618" class="setting-checkbox" {% if SETTINGS.show_0618 %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-show-0786">Fib 0.786</label><input type="checkbox" id="s-show-0786" class="setting-checkbox" {% if SETTINGS.show_0786 %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-fib-buy">Nakupna Fib hladina</label><input type="number" id="s-fib-buy" class="setting-input" step="0.001" value="{{ SETTINGS.fib_buy_level }}"></div>
                        <div class="setting-row"><label for="s-fib-tp">TP / TTP Fib hladina</label><input type="number" id="s-fib-tp" class="setting-input" step="0.001" value="{{ SETTINGS.fib_tp_level }}"></div>
                        <div class="setting-row"><label for="s-lock-1272">Uzamknut na Fib 1.272 + TTP</label><input type="checkbox" id="s-lock-1272" class="setting-checkbox" {% if SETTINGS.lock_at_fib_1272 %}checked{% endif %}></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">3. Predaj: Modra + Cerv. okraj &amp; Ochrany</div>
                        <div class="setting-row"><label for="s-sell-blue-red">Predaj pri modrej + cerv. okraj/knot</label><input type="checkbox" id="s-sell-blue-red" class="setting-checkbox" {% if SETTINGS.sell_on_blue_red_outline_candle %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-sell-live-br">Predaj aj na zivej sviecke</label><input type="checkbox" id="s-sell-live-br" class="setting-checkbox" {% if SETTINGS.sell_on_live_blue_red_outline %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-br-wick">Min. pomer knôtu / okraja</label><input type="number" id="s-br-wick" class="setting-input" step="0.01" value="{{ SETTINGS.blue_red_wick_ratio_min }}"></div>
                        <div class="setting-row"><label for="s-br-strict">Vyzadovat T3/obrat pri predaji</label><input type="checkbox" id="s-br-strict" class="setting-checkbox" {% if SETTINGS.blue_red_require_t3_or_rev %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-use-ttp">Trailing TP zapnuty</label><input type="checkbox" id="s-use-ttp" class="setting-checkbox" {% if SETTINGS.use_trailing_tp %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ttp-cb">TTP callback (%)</label><input type="number" id="s-ttp-cb" class="setting-input" step="0.05" value="{{ SETTINGS.ttp_callback_pct }}"></div>
                        <div class="setting-row"><label for="s-use-ts">Trailing Stop zapnuty</label><input type="checkbox" id="s-use-ts" class="setting-checkbox" {% if SETTINGS.use_trailing %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ts-pct">Trailing Stop (%)</label><input type="number" id="s-ts-pct" class="setting-input" step="0.1" value="{{ SETTINGS.trail_pct }}"></div>
                        <div class="setting-row"><label for="s-use-be">Break-Even zapnuty</label><input type="checkbox" id="s-use-be" class="setting-checkbox" {% if SETTINGS.use_breakeven %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-be-trig">BE aktivacia (%)</label><input type="number" id="s-be-trig" class="setting-input" step="0.05" value="{{ SETTINGS.be_trigger_pct }}"></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">4. Fixny SL &amp; Ochrana proti vrcholu</div>
                        <div class="setting-row"><label for="s-use-sl">Fixny SL zapnuty</label><input type="checkbox" id="s-use-sl" class="setting-checkbox" {% if SETTINGS.use_fixed_sl %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-sl-pct">Fixny SL (%)</label><input type="number" id="s-sl-pct" class="setting-input" step="0.1" value="{{ SETTINGS.fixed_sl_pct }}"></div>
                        <div class="setting-row"><label for="s-fib-cross">Pretinanie / dotyk Fib</label><input type="checkbox" id="s-fib-cross" class="setting-checkbox" {% if SETTINGS.require_fib_buy_cross %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-next-above-fib">Dalsi nakup len nad Fib</label><input type="checkbox" id="s-next-above-fib" class="setting-checkbox" {% if SETTINGS.require_next_buy_above_fib %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-anti-top">Ochrana proti nakupu na vrchole</label><input type="checkbox" id="s-anti-top" class="setting-checkbox" {% if SETTINGS.use_anti_top %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-max-pump">Max rast sviecky (%)</label><input type="number" id="s-max-pump" class="setting-input" step="0.05" value="{{ SETTINGS.max_candle_pump_pct }}"></div>
                        <div class="setting-row"><label for="s-max-wick">Max horny knot (0.1-0.95)</label><input type="number" id="s-max-wick" class="setting-input" step="0.05" value="{{ SETTINGS.max_upper_wick_ratio }}"></div>
                        <div class="setting-row"><label for="s-sim-fees">Simulovat poplatky</label><input type="checkbox" id="s-sim-fees" class="setting-checkbox" {% if SETTINGS.simulate_fees %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-fee-pct">Poplatok 1 strana (%)</label><input type="number" id="s-fee-pct" class="setting-input" step="0.01" value="{{ SETTINGS.taker_fee_pct }}"></div>
                    </div>
                </div>
                <div class="settings-footer">
                    <span id="settings-status" class="text-green mono">Pripravene.</span>
                    <button class="btn btn-on" onclick="saveStrategySettings()">ULOZIT NASTAVENIA</button>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Aktivne pozicie</span></div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Par</th><th>Vstup</th><th>Aktualna</th><th>Fib 1.272</th><th>Cisty PnL</th><th>Stav ochrany</th><th>Akcia</th></tr></thead>
                    <tbody id="active-trades-body"><tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Skener parov (Fib 0.50 / 0.618 / 0.786 / 1.272 + Zlta/Modry lem + T3 smer)</span></div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Par</th><th>Cena</th><th>0.50</th><th>0.618</th><th>0.786</th><th>1.272</th><th>HA / T3 Stav</th><th>Signal</th></tr></thead>
                    <tbody id="scanner-body"><tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:16px;">Nacitavam data...</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">AI Top Gainer Scanner (OKX Spot · Fib 0.50/0.618/0.786/1.272 + Zlta/Modry lem + T3 smer)</span>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                    <span id="ai-gainer-pick" class="badge badge-cyan">AI Najbezpecnejsi: --</span>
                    <button class="btn btn-mini btn-on" onclick="scanTopGainersNow()">SKENOVAT TOP GAINERS</button>
                </div>
            </div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Par</th><th>24h Rast</th><th>Cena</th><th>0.618</th><th>0.786</th><th>1.272</th><th>AI Score</th><th>HA / T3 Stav</th><th>Signal</th></tr></thead>
                    <tbody id="top-gainers-body"><tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:16px;">Cakam na AI Top Gainer sken...</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Historia obchodov &amp; Udrzba pozicii</span>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <button class="btn btn-mini" onclick="clearStuckTrades()">VYCISTIT ZASEKNUTE OBCHODY</button>
                    <button class="btn btn-mini" onclick="clearHistory()">VYCISTIT HISTORIJU</button>
                </div>
            </div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Cas</th><th>Par</th><th>Dovoz</th><th>Cisty PnL</th><th>Poplatky</th></tr></thead>
                    <tbody id="history-body"><tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete obchody.</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Systemove logy</span>
                <button class="btn btn-mini" onclick="clearLogs()">VYCISTIT LOGY</button>
            </div>
            <div class="quantum-panel logs-box" id="logs-container"><div>Cakam na logy...</div></div>
        </section>
    </div>
    <div class="toast-container" id="toast-container"></div>

    <script>
        let activeTfUi = "{{ CURRENT_TIMEFRAME|upper }}";
        let activeParallelUi = {{ SETTINGS.max_parallel|int }};
        let activeBudgetUi = {{ SETTINGS.max_budget_cap|int }};

        function syncControlHighlights() {
            document.querySelectorAll(".tf-btn").forEach((btn) => {
                const bTf = (btn.getAttribute("data-tf") || "").toUpperCase();
                if (bTf === String(activeTfUi || "").toUpperCase()) {
                    btn.classList.add("btn-active-pill");
                } else {
                    btn.classList.remove("btn-active-pill");
                }
            });
            document.querySelectorAll(".parallel-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                if (bVal === parseInt(activeParallelUi || 0, 10)) {
                    btn.classList.add("btn-active-pill");
                } else {
                    btn.classList.remove("btn-active-pill");
                }
            });
            document.querySelectorAll(".budget-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                if (bVal === parseInt(activeBudgetUi || 0, 10)) {
                    btn.classList.add("btn-active-pill");
                } else {
                    btn.classList.remove("btn-active-pill");
                }
            });
            document.getElementById("header-tf").textContent = String(activeTfUi || "15M").toUpperCase();
            document.getElementById("header-parallel").textContent = String(activeParallelUi || 1) + "x";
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
        async function toggleBot() { const js = await postApi("/api/toggle-bot"); if (js.status === "success") { showToast("Bot: " + (js.is_bot_active ? "ACTIVE" : "PAUSED")); refreshStatus(); } }
        async function toggleBtcFilter() { const js = await postApi("/api/toggle-btc-filter"); if (js.status === "success") { showToast("BTC: " + (js.use_btc_filter ? "ON" : "OFF")); refreshStatus(); } }
        async function toggleCompounding() { const js = await postApi("/api/toggle-compounding"); if (js.status === "success") { showToast("COMPOUND: " + (js.compounding_enabled ? "ON" : "OFF")); refreshStatus(); } }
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
        async function sellNow() { const js = await postApi("/api/sell-now"); if (js.status === "success") { showToast("Predane: " + (js.sold || []).join(", ")); refreshStatus(); } }
        async function sellSingleCoin(c) { const js = await postApi("/api/sell-coin/" + c); if (js.status === "success") { showToast("Predane: " + js.sold); refreshStatus(); } }
        async function toggleShadow() {
            const js = await postApi("/api/toggle-shadow");
            if (js.status === "success") { showToast("SHADOW: " + (js.shadow_mode ? "ON" : "OFF")); refreshStatus(); }
        }
        async function scanTopGainersNow() {
            const js = await postApi("/api/scan-top-gainers");
            if (js.status === "success") { showToast("AI Top Gainer sken dokonceny."); refreshStatus(); }
        }
        async function clearStuckTrades() {
            const js = await postApi("/api/clear-stuck-trades");
            if (js.status === "success") { showToast("Vycistene zaseknute obchody: " + (js.cleared || 0)); refreshStatus(); }
        }
        async function clearHistory() {
            const js = await postApi("/api/clear-history");
            if (js.status === "success") { showToast("Vycistena historia: " + (js.cleared || 0)); refreshStatus(); }
        }
        async function clearLogs() { await postApi("/api/clear-logs"); refreshStatus(); }
        async function manualBuyCustom() {
            const inp = document.getElementById("custom-coin");
            const coin = (inp.value || "").trim().toUpperCase();
            if (!coin) return;
            const js = await postApi("/api/manual-buy/" + coin);
            if (js.status === "success") { inp.value = ""; showToast("Nakup odoslany: " + js.symbol); refreshStatus(); }
            else showToast(js.message || "Chyba");
        }
        async function saveStrategySettings() {
            const payload = {
                t3_fast_len: parseInt(document.getElementById("s-t3-fast").value, 10),
                t3_slow_len: parseInt(document.getElementById("s-t3-slow").value, 10),
                t3_alpha: parseFloat(document.getElementById("s-t3-alpha").value),
                require_t3_fast_flip_blue: document.getElementById("s-t3-flip").checked,
                forbid_t3_both_down: document.getElementById("s-t3-both-down").checked,
                require_yellow_ha_buy: document.getElementById("s-ha-yellow").checked,
                allow_live_yellow_buy: document.getElementById("s-live-yellow").checked,
                forbid_red_ha_buy: document.getElementById("s-no-red-ha").checked,
                fib_pivot_len: parseInt(document.getElementById("s-fib-pivot").value, 10),
                show_1272: document.getElementById("s-show-1272").checked,
                show_050: document.getElementById("s-show-050").checked,
                show_0618: document.getElementById("s-show-0618").checked,
                show_0786: document.getElementById("s-show-0786").checked,
                fib_buy_level: parseFloat(document.getElementById("s-fib-buy").value),
                fib_tp_level: parseFloat(document.getElementById("s-fib-tp").value),
                require_fib_buy_cross: document.getElementById("s-fib-cross").checked,
                require_next_buy_above_fib: document.getElementById("s-next-above-fib").checked,
                lock_at_fib_1272: document.getElementById("s-lock-1272").checked,
                sell_on_blue_red_outline_candle: document.getElementById("s-sell-blue-red").checked,
                sell_on_live_blue_red_outline: document.getElementById("s-sell-live-br").checked,
                blue_red_wick_ratio_min: parseFloat(document.getElementById("s-br-wick").value),
                blue_red_require_t3_or_rev: document.getElementById("s-br-strict").checked,
                use_trailing_tp: document.getElementById("s-use-ttp").checked,
                ttp_callback_pct: parseFloat(document.getElementById("s-ttp-cb").value),
                use_trailing: document.getElementById("s-use-ts").checked,
                trail_pct: parseFloat(document.getElementById("s-ts-pct").value),
                use_breakeven: document.getElementById("s-use-be").checked,
                be_trigger_pct: parseFloat(document.getElementById("s-be-trig").value),
                use_fixed_sl: document.getElementById("s-use-sl").checked,
                fixed_sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                use_anti_top: document.getElementById("s-anti-top").checked,
                max_candle_pump_pct: parseFloat(document.getElementById("s-max-pump").value),
                max_upper_wick_ratio: parseFloat(document.getElementById("s-max-wick").value),
                simulate_fees: document.getElementById("s-sim-fees").checked,
                taker_fee_pct: parseFloat(document.getElementById("s-fee-pct").value),
            };
            const r = await fetch("/api/update-strategy-settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const js = await r.json();
            if (js.status === "success") {
                document.getElementById("header-fib").textContent = (js.settings.fib_buy_level) + " / " + (js.settings.fib_tp_level);
                document.getElementById("settings-status").textContent = "Ulozene o " + new Date().toLocaleTimeString("sk-SK");
                showToast("Nastavenia ulozene.");
                refreshStatus();
            }
        }
        async function refreshStatus() {
            try {
                const r = await fetch("/api/status", { cache: "no-store" });
                if (!r.ok) return;
                const d = await r.json();
                if (d.tf) activeTfUi = String(d.tf).toUpperCase();
                const srvSettings = d.settings || {};
                if (srvSettings.max_parallel) activeParallelUi = parseInt(srvSettings.max_parallel, 10);
                if (srvSettings.max_budget_cap) activeBudgetUi = parseInt(srvSettings.max_budget_cap, 10);
                syncControlHighlights();

                document.getElementById("header-balance").textContent = Number(d.balance || 0).toFixed(2) + " " + (d.balance_ccy || "USDC");
                document.getElementById("current-stage").textContent = d.current_stage || "";
                document.getElementById("last-update-tag").textContent = "Aktualizacia: " + (d.server_time || "--:--:--");

                const st = d.stats || {};
                document.getElementById("stat-winrate").textContent = Number(st.win_rate || 0).toFixed(1) + "%";
                document.getElementById("stat-trades").textContent = String(st.total_trades || 0);
                document.getElementById("stat-winloss").textContent = (st.wins || 0) + "W / " + (st.losses || 0) + "L";
                const netPnl = Number(st.total_pnl || 0);
                const pnlEl = document.getElementById("stat-pnl");
                pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                pnlEl.className = "stat-value " + (netPnl >= 0 ? "text-green" : "text-red");
                document.getElementById("stat-pnl-sub").textContent = "Hruby: " + Number(st.gross_pnl || 0).toFixed(2) + " $ | Poplatky: -" + Number(st.total_fees || 0).toFixed(2) + " $";

                const act = d.active_trades || {};
                const keys = Object.keys(act);
                document.getElementById("sell-btn").disabled = keys.length === 0;
                const actBody = document.getElementById("active-trades-body");
                if (!keys.length) {
                    actBody.innerHTML = "<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>";
                } else {
                    actBody.innerHTML = keys.map((c) => {
                        const t = act[c];
                        const p = Number(t.live_pnl_pct || 0);
                        const u = Number(t.live_pnl_usdc || 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        const stTxt = (t.fib_1272_locked ? "1.272 UZAMKNUTE + TTP" : (t.ttp_active ? "TTP" : (t.be_active ? "BE" : "AKTIVNE")));
                        return "<tr><td><b>" + t.market_pair + "</b></td><td>" + Number(t.entry_price).toFixed(4) + "</td><td>" + Number(t.current_price).toFixed(4) + "</td><td>" + (t.fib_tp_level ? Number(t.fib_tp_level).toFixed(4) : "--") + "</td><td class="" + cls + "">" + (u >= 0 ? "+" : "") + p.toFixed(2) + "% (" + (u >= 0 ? "+" : "") + u.toFixed(2) + " $)</td><td>" + stTxt + "</td><td><button class="btn btn-mini btn-sell" onclick="sellSingleCoin("" + c + "")">SELL</button></td></tr>";
                    }).join("");
                }

                const shBtn = document.getElementById("shadow-btn");
                if (shBtn) {
                    const shOn = Boolean(d.shadow_mode);
                    shBtn.textContent = "SHADOW: " + (shOn ? "ON" : "OFF");
                    shBtn.className = "btn " + (shOn ? "btn-active-pill" : "btn-off");
                }

                const sc = d.scanner || {};
                const scKeys = Object.keys(sc);
                const scBody = document.getElementById("scanner-body");
                if (scKeys.length) {
                    scBody.innerHTML = scKeys.map((c) => {
                        const x = sc[c];
                        const col = x.status_color || "muted";
                        const badgeCls = "badge badge-" + col;
                        const rowCls = col !== "muted" ? "row-" + col : "";
                        const haBadge = String(x.ha_state || "").includes("CERVENA") ? "badge badge-red" : (String(x.ha_state || "").includes("ZLTA") ? "badge badge-yellow" : "badge badge-cyan");
                        return "<tr class="" + rowCls + ""><td><b>" + x.symbol + "</b></td><td>" + Number(x.price || 0).toFixed(4) + "</td><td>" + Number(x.fib_050 || 0).toFixed(4) + "</td><td>" + Number(x.fib_0618 || 0).toFixed(4) + "</td><td>" + Number(x.fib_0786 || 0).toFixed(4) + "</td><td>" + Number(x.fib_1272 || 0).toFixed(4) + "</td><td><span class="" + haBadge + "">" + (x.ha_state || "--") + "</span> <span class="badge badge-muted">" + (x.t3_dir || "") + "</span></td><td><span class="" + badgeCls + "">" + (x.exec_signal || x.signal) + "</span></td></tr>";
                    }).join("");
                }

                const pick = d.top_gainer_pick || {};
                const pickEl = document.getElementById("ai-gainer-pick");
                if (pickEl) {
                    if (pick.symbol) {
                        pickEl.textContent = "AI Najbezpecnejsi: " + pick.symbol + " (Score " + Number(pick.ai_score || 0).toFixed(1) + " · +" + Number(pick.gain_24h_pct || 0).toFixed(1) + "%)";
                    } else {
                        pickEl.textContent = "AI Najbezpecnejsi: --";
                    }
                }

                const tg = d.top_gainers || {};
                const tgKeys = Object.keys(tg);
                const tgBody = document.getElementById("top-gainers-body");
                if (tgKeys.length && tgBody) {
                    tgBody.innerHTML = tgKeys.map((c) => {
                        const g = tg[c];
                        const col = g.status_color || "muted";
                        const badgeCls = "badge badge-" + col;
                        const rowCls = col !== "muted" ? "row-" + col : "";
                        const haBadge = String(g.ha_state || "").includes("CERVENA") ? "badge badge-red" : (String(g.ha_state || "").includes("ZLTA") ? "badge badge-yellow" : "badge badge-cyan");
                        return "<tr class="" + rowCls + ""><td><b>" + g.symbol + "</b></td><td class="text-green">+" + Number(g.gain_24h_pct || 0).toFixed(2) + "%</td><td>" + Number(g.price || 0).toFixed(4) + "</td><td>" + Number(g.fib_0618 || 0).toFixed(4) + "</td><td>" + Number(g.fib_0786 || 0).toFixed(4) + "</td><td>" + Number(g.fib_1272 || 0).toFixed(4) + "</td><td><b>" + Number(g.ai_score || 0).toFixed(1) + "</b></td><td><span class="" + haBadge + "">" + (g.ha_state || "--") + "</span> <span class="badge badge-muted">" + (g.t3_dir || "") + "</span></td><td><span class="" + badgeCls + "">" + (g.exec_signal || "") + "</span></td></tr>";
                    }).join("");
                }

                const hist = d.history || [];
                const hBody = document.getElementById("history-body");
                if (hist.length) {
                    hBody.innerHTML = hist.slice(0, 30).map((h) => {
                        const u = Number(h.pnl_usdc || 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        return "<tr><td>" + h.time + "</td><td><b>" + h.symbol + "</b></td><td>" + h.reason + "</td><td class="" + cls + "">" + (u >= 0 ? "+" : "") + Number(h.pnl_pct || 0).toFixed(2) + "% (" + (u >= 0 ? "+" : "") + u.toFixed(2) + " $)</td><td>-" + Number(h.fee_usdc || 0).toFixed(2) + " $</td></tr>";
                    }).join("");
                }

                const logs = d.logs || [];
                const lBox = document.getElementById("logs-container");
                if (logs.length) lBox.innerHTML = logs.slice(0, 80).map((l) => "<div>" + l + "</div>").join("");
            } catch (_) {}
        }
        syncControlHighlights();
        refreshStatus();
        setInterval(refreshStatus, 4000);
    </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    template = Template(HTML_TEMPLATE_CONTENT)
    rendered = template.render(
        IS_BOT_ACTIVE=IS_BOT_ACTIVE,
        CURRENT_TIMEFRAME=CURRENT_TIMEFRAME,
        CURRENT_STAGE=CURRENT_STAGE,
        SETTINGS=SETTINGS,
        TOP_LIQUID_SYMBOLS=TOP_LIQUID_SYMBOLS,
    )
    return HTMLResponse(content=rendered)


@app.get("/api/status")
async def get_status():
    _prune_old_logs()
    balance = await fetch_account_capital("USDC")
    return JSONResponse({
        "is_bot_active": IS_BOT_ACTIVE,
        "tf": CURRENT_TIMEFRAME,
        "current_stage": CURRENT_STAGE,
        "market_regime": MARKET_REGIME,
        "is_sideways_market": IS_SIDEWAYS_MARKET,
        "balance": round(balance, 2),
        "balance_ccy": ACTIVE_BALANCE_CCY,
        "server_time": get_sk_time_str(),
        "stats": calculate_stats(),
        "settings": get_strategy_settings_dict(),
        "shadow_mode": SHADOW_MODE_ENABLED,
        "shadow_trades": SHADOW_TRADES,
        "shadow_history": SHADOW_HISTORY[:30],
        "shadow_stats": calculate_shadow_stats(),
        "top_gainers": TOP_GAINER_SCANNER_CACHE,
        "top_gainer_pick": TOP_GAINER_PICK,
        "last_top_gainer_scan": LAST_TOP_GAINER_SCAN_STR,
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:80],
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
