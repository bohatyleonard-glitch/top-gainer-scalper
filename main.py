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
        return "/var/data/apex_ai_bot_state.json"
    except Exception:
        return "apex_ai_bot_state.json"


STATE_FILE = _resolve_state_file_path()
LOG_RETENTION_SEC = 2 * 3600
LOG_24H_RETENTION_SEC = 24 * 3600
BALANCE_CACHE_TTL_SEC = 15.0
_BALANCE_429_BACKOFF_UNTIL = 0.0


def _resolve_ai_memory_path() -> str:
    custom_path = os.getenv("AI_MEMORY_FILE", "").strip()
    if custom_path:
        return custom_path
    state_dir = os.path.dirname(STATE_FILE)
    if state_dir and os.path.isdir(state_dir):
        return os.path.join(state_dir, "ai_memory.json")
    if os.path.isdir("/var/data"):
        return "/var/data/ai_memory.json"
    return "ai_memory.json"


def _resolve_shadow_trades_path() -> str:
    custom_path = os.getenv("SHADOW_TRADES_FILE", "").strip()
    if custom_path:
        return custom_path
    state_dir = os.path.dirname(STATE_FILE)
    if state_dir and os.path.isdir(state_dir):
        return os.path.join(state_dir, "shadow_pine_trades.json")
    if os.path.isdir("/var/data"):
        return "/var/data/shadow_pine_trades.json"
    return "shadow_pine_trades.json"


AI_MEMORY_FILE = _resolve_ai_memory_path()
SHADOW_TRADES_FILE = _resolve_shadow_trades_path()
ALLOWED_TIMEFRAMES = ["5m", "8m", "10m", "15m", "20m", "30m", "45m", "2h", "4h"]
ALLOWED_BUDGET_CAPS = [500, 1000, 2000, 3000, 5000, 10000]

# Pary, ktore demo ucet nepodporuje alebo ich nechces obchodovat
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

AI_FEATURE_COUNT = 9

# --- GLOBALNY STAV BOTA ---
IS_BOT_ACTIVE = True
CURRENT_TIMEFRAME = "15M"
CURRENT_STAGE = "STAV: Cisty start bota (Pine logika + nastavenia z APEX panela)..."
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
WAIT_FOR_SIGNAL_RESET: dict[str, bool] = {}
WAITING_FOR_SELL_AFTER_EXIT: dict[str, bool] = {}
CLOSED_TRADES_HISTORY: list[dict] = []
AI_LEARNED_TRADES: list[dict] = []
MARKET_SCANNER_CACHE: dict[str, dict] = {}
SYSTEM_LOG_ENTRIES: list[dict] = []
SYSTEM_LOG_24H_ENTRIES: list[dict] = []
SYSTEM_LOGS: list[str] = []
trade_lock = asyncio.Lock()

# --- IMAGINARNY ("SHADOW") PINE SIMULATOR ---
SHADOW_OPEN_TRADES: dict[str, dict] = {}
SHADOW_CLOSED_TRADES: list[dict] = []
SHADOW_LAST_PROCESSED_BAR_TS: dict[str, str] = {}

SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "use_btc_filter": False,
    "reentry_cooldown_sec": 120,
    "require_sell_before_rebuy": False,
    "mode_choice": "ALL_GREEN",
    "require_green_ha_buy": False,
    "require_bull_tf_buy": False,
    "strict_buy_filter": False,
    "fast_len": 5,
    "slow_len": 20,
    "signal_len": 9,
    "pred_look": 3,
    "pivot_len": 2,
    "fib_choice": "0.786",
    "use_fixed_sl": False,
    "fixed_sl_pct": 1.5,
    "use_fixed_tp": False,
    "fixed_tp_pct": 1.2,
    "use_trailing": True,
    "trail_pct": 1.5,
    "use_breakeven": True,
    "be_trigger_pct": 1.2,
    "use_trailing_tp": True,
    "ttp_trigger_pct": 1.2,
    "ttp_callback_pct": 0.4,
    "use_ha_exit": True,
    "ha_exit_consecutive": 2,
    "sell_on_osc_reversal": False,
    "block_sideways_buy": False,
    "min_rel_volume": 0.0,
    "use_anti_chase": False,
    "max_candle_pump_pct": 0.9,
    "max_ema9_dist_pct": 0.7,
    "max_upper_wick_ratio": 0.45,
    "max_entry_slip_pct": 0.35,
    "use_ai_filter": False,
    "ai_min_prob": 0.38,
    "simulate_fees": True,
    "taker_fee_pct": 0.10,
    "shadow_sim_enabled": True,
    "shadow_learn_ai": True,
    "shadow_pine_use_filters": True,
}

AI_STATE = {
    "weights": [0.0] * AI_FEATURE_COUNT,
    "bias": 0.0,
    "samples_count": 0,
    "live_learned_count": 0,
    "live_wins_count": 0,
    "win_rate_train": 0.0,
    "accuracy_train": 0.0,
    "trained_at": "--",
    "last_symbol": "--",
    "last_prob": None,
    "last_factors": "--",
    "blocked_count": 0,
    "passed_count": 0,
    "_last_train_ts": 0.0,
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
    elif any(k in upper for k in ["NAKUP", "UZAVRETA POZICIA", "PREDAJ", "SIGNAL 'BUY'", "SIGNAL 'SELL'", "SHADOW"]):
        cat = "TRADE"
    elif any(k in upper for k in ["BLOK", "POZASTAVENY", "ZABLOKOVANY", "PAUZA"]):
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

    for base in [OKX_PUBLIC_URL, "https://www.okx.com", "https://aws.okx.com"]:
        base_clean = base.strip().rstrip("/")
        if not base_clean:
            continue
        res = _http_get_json_sync(f"{base_clean}{path_and_query}")
        if res.get("code") == "0" and res.get("data"):
            return res

    if bar_val in _CUSTOM_BAR_AGGREGATION and parsed_url.path.endswith("/api/v5/market/candles"):
        src_bar, factor = _CUSTOM_BAR_AGGREGATION[bar_val]
        orig_limit = int(qs.get("limit", ["120"])[0] or "120")
        need_limit = min(300, max(60, orig_limit * factor + factor))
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


def classify_trade_style(tf_str: str, source: str = "AUTO") -> str:
    if str(source).upper() == "MANUAL":
        return "MANUAL"
    tf_clean = str(tf_str).lower().strip()
    if tf_clean in ("30m", "45m", "1h", "2h", "4h"):
        return "SWING"
    return "SCALPING"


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
    entry_features: list[float] | None = None,
    trade_style: str = "SCALPING",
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
        "style": trade_style,
        "entry_features": entry_features,
    }
    CLOSED_TRADES_HISTORY.insert(0, trade_rec)
    if len(CLOSED_TRADES_HISTORY) > 200:
        del CLOSED_TRADES_HISTORY[200:]
    if entry_features and len(entry_features) >= 6:
        AI_LEARNED_TRADES.insert(0, {
            "time": trade_rec["time"],
            "symbol": symbol,
            "result_badge": result_badge,
            "pnl_pct": trade_rec["pnl_pct"],
            "pnl_usdc": trade_rec["pnl_usdc"],
            "gross_pnl_pct": trade_rec["gross_pnl_pct"],
            "gross_pnl_usdc": trade_rec["gross_pnl_usdc"],
            "fee_usdc": trade_rec["fee_usdc"],
            "reason": reason,
            "style": trade_style,
            "entry_features": [round(safe_float(x), 5) for x in entry_features],
        })
        if len(AI_LEARNED_TRADES) > 200:
            del AI_LEARNED_TRADES[200:]
    record_trade_pattern_experience(
        symbol=symbol,
        pnl_pct=pnl_pct,
        pnl_usdc=pnl_usdc,
        exit_reason=reason,
        features=entry_features,
        tf_str=CURRENT_TIMEFRAME,
        mode_str=SETTINGS.get("mode_choice", "FIB"),
    )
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


def calculate_shadow_stats() -> dict:
    total = len(SHADOW_CLOSED_TRADES)
    wins = sum(1 for t in SHADOW_CLOSED_TRADES if safe_float(t.get("pnl_usdc")) > 0)
    losses = total - wins
    net_pnl = sum(safe_float(t.get("pnl_usdc")) for t in SHADOW_CLOSED_TRADES)
    gross_pnl = sum(safe_float(t.get("gross_pnl_usdc"), safe_float(t.get("pnl_usdc"))) for t in SHADOW_CLOSED_TRADES)
    fees = sum(safe_float(t.get("fee_usdc"), 0.0) for t in SHADOW_CLOSED_TRADES)
    win_rate = (wins / total * 100.0) if total > 0 else 0.0
    return {
        "enabled": bool(SETTINGS.get("shadow_sim_enabled", True)),
        "learn_ai": bool(SETTINGS.get("shadow_learn_ai", True)),
        "open_count": len(SHADOW_OPEN_TRADES),
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": round(win_rate, 1),
        "net_pnl": round(net_pnl, 2),
        "gross_pnl": round(gross_pnl, 2),
        "total_fees": round(fees, 2),
        "file": SHADOW_TRADES_FILE,
    }


def save_shadow_trades():
    try:
        _ensure_parent_dir(SHADOW_TRADES_FILE)
        payload = {
            "saved_at": get_sk_time_str(),
            "stats": calculate_shadow_stats(),
            "open_trades": SHADOW_OPEN_TRADES,
            "closed_trades": SHADOW_CLOSED_TRADES[:300],
        }
        tmp_path = f"{SHADOW_TRADES_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, SHADOW_TRADES_FILE)
    except Exception:
        pass


def load_shadow_trades():
    global SHADOW_OPEN_TRADES, SHADOW_CLOSED_TRADES
    try:
        if not os.path.exists(SHADOW_TRADES_FILE):
            return
        with open(SHADOW_TRADES_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return
        open_t = payload.get("open_trades")
        if isinstance(open_t, dict):
            SHADOW_OPEN_TRADES.clear()
            SHADOW_OPEN_TRADES.update(open_t)
        closed_t = payload.get("closed_trades")
        if isinstance(closed_t, list):
            SHADOW_CLOSED_TRADES[:] = closed_t[:300]
    except Exception:
        pass


def _eval_pine_shadow_filters(
    idx: int,
    closed_candles: list,
    ha_closes: list,
    ha_opens: list,
    ha_highs: list,
    ha_lows: list,
    volumes: list,
    close_ema_9: list,
    oscillator: list,
    signal_line: list,
    bar_tf: str,
) -> tuple[bool, str]:
    """
    Vyhodnoti nastavene filtre nad aktualnou uzavretou svieckou pre Shadow Pine obchody
    (zelena HA sviecka, BYCI trh, bocny trh, min. objem, anti-chase, prisny filter, AI filter).
    """
    n = len(closed_candles)
    ha_is_green = ha_closes[idx] > ha_opens[idx]
    cl_i = ha_closes[idx]
    ema9_i = close_ema_9[idx] if idx < len(close_ema_9) and close_ema_9[idx] else cl_i

    if bool(SETTINGS.get("require_green_ha_buy", False)) and not ha_is_green:
        return False, "HA sviecka nie je zelena"

    if bool(SETTINGS.get("require_bull_tf_buy", False)):
        if IS_SIDEWAYS_MARKET or str(MARKET_REGIME).upper() != "BULL":
            return False, f"Trh nie je BYCI ({MARKET_REGIME})"

    if bool(SETTINGS.get("block_sideways_buy", False)) and IS_SIDEWAYS_MARKET:
        return False, "Bocny trh (SIDEWAYS)"

    if bool(SETTINGS.get("strict_buy_filter", False)):
        above_prev_high = (idx == 0) or (cl_i > ha_highs[idx - 1])
        if not (ha_is_green and (cl_i > ema9_i) and above_prev_high):
            return False, "Prisny filter (HA/EMA9/High)"

    min_rel_vol = float(SETTINGS.get("min_rel_volume", 0.0))
    if min_rel_vol > 0:
        vol_win = volumes[max(0, idx - 14): idx]
        avg_v = (sum(vol_win) / len(vol_win)) if vol_win else 0.0
        rel_v = (volumes[idx] / avg_v) if avg_v > 0 else 1.0
        if rel_v < min_rel_vol:
            return False, f"Nizky objem ({rel_v:.2f}x < {min_rel_vol:.2f}x)"

    if bool(SETTINGS.get("use_anti_chase", False)) and idx < len(closed_candles):
        last_raw = closed_candles[idx]
        raw_o = safe_float(last_raw[1])
        raw_h = safe_float(last_raw[2])
        raw_l = safe_float(last_raw[3])
        raw_c = safe_float(last_raw[4])
        candle_pump_pct = ((raw_c - raw_o) / raw_o * 100.0) if raw_o > 0 else 0.0
        dist_ema9_pct = ((raw_c - ema9_i) / ema9_i * 100.0) if ema9_i > 0 else 0.0
        c_range = max(1e-9, raw_h - raw_l)
        upper_wick = max(0.0, raw_h - max(raw_o, raw_c))
        wick_ratio = upper_wick / c_range

        max_pump = float(SETTINGS.get("max_candle_pump_pct", 0.9))
        max_ema_dist = float(SETTINGS.get("max_ema9_dist_pct", 0.7))
        max_wick = float(SETTINGS.get("max_upper_wick_ratio", 0.45))

        if candle_pump_pct > max_pump:
            return False, f"Anti-Top rast +{candle_pump_pct:.2f}%"
        if dist_ema9_pct > max_ema_dist:
            return False, f"Anti-Top EMA9 +{dist_ema9_pct:.2f}%"
        if wick_ratio > max_wick:
            return False, f"Anti-Top knot {wick_ratio*100:.0f}%"

    if bool(SETTINGS.get("use_ai_filter", False)):
        readiness_info = compute_ai_readiness_info()
        if readiness_info.get("is_mature_for_filter", False):
            # Pouzijeme aktualne featury pre skore
            pass

    return True, "OK"


def run_shadow_pine_simulator_for_symbol_sync(symbol: str, bar_tf: str, exact_fib_close_rule: bool = True):
    """
    Imaginarny ('shadow') Pine simulator postaveny na logike prilozeneho Pine skriptu
    (DOKAZAL_SOM_TO_SYNC: Volume Oscilator + Predikcia + Pivot/Fibonacci + TS/BE/TTP/HA Exit)
    s volitelnym zapnutim nastavenych filtrov (SETTINGS["shadow_pine_use_filters"]).
    """
    if not SETTINGS.get("shadow_sim_enabled", True):
        return
    if symbol in EXCLUDED_SYMBOLS:
        return

    coin_key = symbol.split("-")[0]
    res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=120")
    if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 30:
        return

    candles = list(reversed(res["data"]))
    closed_candles = candles[:-1]
    n = len(closed_candles)
    if n < 30:
        return

    latest_bar_ts = str(closed_candles[-1][0])
    prev_bar_ts = SHADOW_LAST_PROCESSED_BAR_TS.get(coin_key)
    if prev_bar_ts == latest_bar_ts and coin_key not in SHADOW_OPEN_TRADES:
        return

    ha_closes, ha_opens, ha_highs, ha_lows, volumes = [], [], [], [], []
    for i, c in enumerate(closed_candles):
        o, h, l, cl, v = safe_float(c[1]), safe_float(c[2]), safe_float(c[3]), safe_float(c[4]), safe_float(c[5])
        ha_cl = (o + h + l + cl) / 4.0
        ha_op = (o + cl) / 2.0 if i == 0 else (ha_opens[-1] + ha_closes[-1]) / 2.0
        ha_hi = max(h, ha_op, ha_cl)
        ha_lo = min(l, ha_op, ha_cl)
        ha_closes.append(ha_cl)
        ha_opens.append(ha_op)
        ha_highs.append(ha_hi)
        ha_lows.append(ha_lo)
        volumes.append(v)

    fast_len = max(1, int(SETTINGS.get("fast_len", 5)))
    slow_len = max(1, int(SETTINGS.get("slow_len", 20)))
    signal_len = max(1, int(SETTINGS.get("signal_len", 9)))
    pred_look = max(1, min(10, int(SETTINGS.get("pred_look", 3))))
    pivot_len = max(1, min(10, int(SETTINGS.get("pivot_len", 2))))
    fib_choice = str(SETTINGS.get("fib_choice", "0.786"))
    mode_choice = str(SETTINGS.get("mode_choice", "ALL_GREEN")).upper()
    use_filters = bool(SETTINGS.get("shadow_pine_use_filters", True))

    use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
    fixed_sl_pct = float(SETTINGS.get("fixed_sl_pct", 1.5))
    use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", False))
    fixed_tp_pct = float(SETTINGS.get("fixed_tp_pct", 1.2))
    use_trailing = bool(SETTINGS.get("use_trailing", True))
    trail_pct = float(SETTINGS.get("trail_pct", 1.5))
    use_breakeven = bool(SETTINGS.get("use_breakeven", True))
    be_trigger_pct = float(SETTINGS.get("be_trigger_pct", 0.35))
    use_trailing_tp = bool(SETTINGS.get("use_trailing_tp", True))
    ttp_trigger_pct = float(SETTINGS.get("ttp_trigger_pct", 0.8))
    ttp_callback_pct = float(SETTINGS.get("ttp_callback_pct", 0.2))
    use_ha_exit = bool(SETTINGS.get("use_ha_exit", True))
    ha_exit_consecutive = max(1, min(3, int(SETTINGS.get("ha_exit_consecutive", 2))))
    sell_on_osc_reversal = bool(SETTINGS.get("sell_on_osc_reversal", False))

    vol_dirs = [volumes[i] if ha_closes[i] > ha_opens[i] else -volumes[i] for i in range(n)]
    fast_ma = calc_ema_series(vol_dirs, fast_len)
    slow_ma = calc_ema_series(vol_dirs, slow_len)
    oscillator = [fast_ma[i] - slow_ma[i] for i in range(n)]
    signal_line = calc_ema_series(oscillator, signal_len)
    close_ema_9 = calc_ema_series(ha_closes, 9)
    close_ema_50 = calc_ema_series(ha_closes, 50)
    lr0 = calc_linreg_series(oscillator, pred_look, 0)
    lr1 = calc_linreg_series(oscillator, pred_look, pred_look if pred_look > 1 else 1)
    raw_slope = [(lr0[i] - lr1[i]) if (lr0[i] is not None and lr1[i] is not None) else None for i in range(n)]
    smooth_slope = calc_wma_series(raw_slope, 3)
    predicted_next = [(oscillator[i] + smooth_slope[i]) if smooth_slope[i] is not None else oscillator[i] for i in range(n)]

    last_high = None
    last_low = None
    for i in range(n):
        if i >= 2 * pivot_len:
            p_idx = i - pivot_len
            left_h = ha_highs[p_idx - pivot_len: p_idx]
            right_h = ha_highs[p_idx + 1: p_idx + pivot_len + 1]
            cand_h = ha_highs[p_idx]
            if all(cand_h > x for x in left_h) and all(cand_h >= x for x in right_h):
                last_high = cand_h
            left_l = ha_lows[p_idx - pivot_len: p_idx]
            right_l = ha_lows[p_idx + 1: p_idx + pivot_len + 1]
            cand_l = ha_lows[p_idx]
            if all(cand_l < x for x in left_l) and all(cand_l <= x for x in right_l):
                last_low = cand_l

    fib_target = None
    if last_high is not None and last_low is not None:
        rng_fib = last_high - last_low
        fib_ratio = 0.786
        if fib_choice == "0.50":
            fib_ratio = 0.50
        elif fib_choice == "0.618":
            fib_ratio = 0.618
        fib_target = last_high - rng_fib * fib_ratio

    idx = n - 1
    osc_i = oscillator[idx]
    sig_i = signal_line[idx]
    pred_i = predicted_next[idx]
    cl_i = ha_closes[idx]
    ema9_i = close_ema_9[idx]
    ha_is_green = ha_closes[idx] > ha_opens[idx]
    ha_is_red = ha_closes[idx] < ha_opens[idx]

    cond_volume_bullish = (osc_i > 0.0) and (osc_i > sig_i) and (pred_i > osc_i)
    cond_volume_crossover = (idx > 0) and (oscillator[idx - 1] <= signal_line[idx - 1]) and (osc_i > sig_i) and (osc_i > 0.0)
    cond_ema9 = cl_i > ema9_i

    # Podla prilozeneho Pine skriptu: fib_touch = not na(fib_target) and (r_close > fib_target)
    fib_touch = (fib_target is not None) and (cl_i > fib_target if exact_fib_close_rule else (ha_lows[idx] <= fib_target))

    if mode_choice == "BREAKOUT":
        pine_buy_signal = cond_volume_crossover or (cond_volume_bullish and cond_ema9)
    elif mode_choice == "FIB":
        pine_buy_signal = cond_volume_bullish and fib_touch
    else:
        pine_buy_signal = cond_volume_bullish and (cond_volume_crossover or cond_ema9)

    filter_ok = True
    filter_reason = "OFF"
    if use_filters:
        filter_ok, filter_reason = _eval_pine_shadow_filters(
            idx, closed_candles, ha_closes, ha_opens, ha_highs, ha_lows, volumes, close_ema_9, oscillator, signal_line, bar_tf
        )
        if filter_ok and bool(SETTINGS.get("use_ai_filter", False)):
            readiness_info = compute_ai_readiness_info()
            if readiness_info.get("is_mature_for_filter", False):
                feats_check = extract_ai_features(
                    idx, ha_closes, ha_opens, ha_highs, ha_lows, volumes, oscillator, signal_line, close_ema_9, predicted_next, close_ema_50
                )
                p_ai = predict_ai_probability(feats_check)
                min_p = float(SETTINGS.get("ai_min_prob", 0.38))
                if p_ai is not None and p_ai < min_p:
                    filter_ok = False
                    filter_reason = f"AI {p_ai*100:.1f}% < {min_p*100:.1f}%"

    shadow_buy_signal = pine_buy_signal and filter_ok

    ha_exit_triggered = False
    if use_ha_exit:
        if ha_exit_consecutive == 1:
            ha_exit_triggered = ha_is_red
        elif ha_exit_consecutive == 2:
            ha_exit_triggered = (idx >= 1) and ha_is_red and (ha_closes[idx - 1] < ha_opens[idx - 1])
        else:
            ha_exit_triggered = (idx >= 2) and ha_is_red and (ha_closes[idx - 1] < ha_opens[idx - 1]) and (ha_closes[idx - 2] < ha_opens[idx - 2])

    osc_cross_down = (
        sell_on_osc_reversal
        and idx > 0
        and (
            ((oscillator[idx - 1] >= signal_line[idx - 1]) and (osc_i < sig_i))
            or ((oscillator[idx - 1] >= 0.0) and (osc_i < 0.0))
        )
    )

    state_changed = False

    if coin_key in SHADOW_OPEN_TRADES and prev_bar_ts != latest_bar_ts:
        sh = SHADOW_OPEN_TRADES[coin_key]
        entry_p = safe_float(sh.get("entry_price"), cl_i)
        highest_p = max(safe_float(sh.get("highest_price"), entry_p), ha_highs[idx], cl_i)
        sh["highest_price"] = highest_p
        sh["current_price"] = cl_i

        if use_breakeven and not sh.get("be_active", False):
            if cl_i >= entry_p * (1.0 + be_trigger_pct / 100.0) or highest_p >= entry_p * (1.0 + be_trigger_pct / 100.0):
                sh["be_active"] = True

        if use_trailing_tp:
            if not sh.get("ttp_active", False) and (cl_i >= entry_p * (1.0 + ttp_trigger_pct / 100.0) or highest_p >= entry_p * (1.0 + ttp_trigger_pct / 100.0)):
                sh["ttp_active"] = True
                sh["ttp_stop_price"] = highest_p * (1.0 - ttp_callback_pct / 100.0)
            elif sh.get("ttp_active", False):
                sh["ttp_stop_price"] = highest_p * (1.0 - ttp_callback_pct / 100.0)

        trail_stop = highest_p * (1.0 - trail_pct / 100.0)
        if use_breakeven and sh.get("be_active", False):
            trail_stop = max(trail_stop, entry_p)
        sh["trail_stop_price"] = trail_stop

        exit_reason = None
        if use_fixed_sl and cl_i <= entry_p * (1.0 - fixed_sl_pct / 100.0):
            exit_reason = f"Shadow Fixny SL (-{fixed_sl_pct}%)"
        elif use_fixed_tp and cl_i >= entry_p * (1.0 + fixed_tp_pct / 100.0) and not use_trailing_tp:
            exit_reason = f"Shadow Fixny TP (+{fixed_tp_pct}%)"
        elif use_trailing_tp and sh.get("ttp_active", False) and sh.get("ttp_stop_price") is not None and cl_i <= safe_float(sh.get("ttp_stop_price")):
            exit_reason = f"Shadow Pine SELL (Trailing TP -{ttp_callback_pct}%)"
        elif use_trailing and cl_i < trail_stop:
            exit_reason = f"Shadow Pine SELL (Trailing Stop -{trail_pct}%)"
        elif ha_exit_triggered:
            exit_reason = f"Shadow Pine SELL (HA Exit {ha_exit_consecutive}x)"
        elif osc_cross_down:
            exit_reason = "Shadow Pine SELL (Obrat oscilatora)"

        if exit_reason:
            notional = safe_float(sh.get("notional_usdc"), 100.0)
            gross_pct = ((cl_i - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
            gross_usdc = notional * (gross_pct / 100.0)
            exit_val = max(0.0, notional + gross_usdc)
            _, _, fee_usdc = calc_simulated_fee_metrics(notional, exit_val)
            net_usdc = gross_usdc - fee_usdc
            net_pct = (net_usdc / notional * 100.0) if notional > 0 else 0.0

            closed_rec = {
                "time": get_sk_time_str(),
                "symbol": symbol,
                "tf": bar_tf.upper(),
                "mode": mode_choice,
                "entry_price": round(entry_p, 6),
                "exit_price": round(cl_i, 6),
                "pnl_pct": round(net_pct, 2),
                "pnl_usdc": round(net_usdc, 2),
                "gross_pnl_pct": round(gross_pct, 2),
                "gross_pnl_usdc": round(gross_usdc, 2),
                "fee_usdc": round(fee_usdc, 4),
                "reason": exit_reason,
                "is_win": net_usdc > 0,
                "entry_features": sh.get("entry_features"),
            }
            SHADOW_CLOSED_TRADES.insert(0, closed_rec)
            if len(SHADOW_CLOSED_TRADES) > 300:
                del SHADOW_CLOSED_TRADES[300:]
            del SHADOW_OPEN_TRADES[coin_key]
            state_changed = True

            if SETTINGS.get("shadow_learn_ai", True) and sh.get("entry_features"):
                learn_from_closed_trade(
                    sh.get("entry_features"),
                    net_usdc,
                    trade_style="SHADOW_PINE",
                    pnl_pct=net_pct,
                    persist=False,
                )
            s_stats = calculate_shadow_stats()
            log_event(
                f"SHADOW Pine uzavrety {symbol} [{bar_tf.upper()}] ({exit_reason}) | "
                f"Net PnL: {net_pct:+.2f}% ({net_usdc:+.2f}$) | Shadow WR: {s_stats['win_rate']:.1f}% ({s_stats['wins']}W/{s_stats['losses']}L)",
                persist=False,
            )

    if prev_bar_ts != latest_bar_ts:
        SHADOW_LAST_PROCESSED_BAR_TS[coin_key] = latest_bar_ts
        if pine_buy_signal and not filter_ok and use_filters:
            log_block_throttled(f"SHADOW_{symbol}", f"Shadow BUY odfiltrovany: {filter_reason}", cooldown_sec=180.0)
        if shadow_buy_signal and coin_key not in SHADOW_OPEN_TRADES and cl_i > 0:
            feats = extract_ai_features(
                idx,
                ha_closes,
                ha_opens,
                ha_highs,
                ha_lows,
                volumes,
                oscillator,
                signal_line,
                close_ema_9,
                predicted_next,
                close_ema_50,
            )
            SHADOW_OPEN_TRADES[coin_key] = {
                "symbol": symbol,
                "tf": bar_tf.upper(),
                "mode": mode_choice,
                "filters_active": use_filters,
                "entry_price": cl_i,
                "current_price": cl_i,
                "highest_price": cl_i,
                "notional_usdc": 100.0,
                "be_active": False,
                "ttp_active": False,
                "ttp_stop_price": None,
                "trail_stop_price": None,
                "opened_at": get_sk_time_str(),
                "ha_green_at_entry": ha_is_green,
                "entry_features": feats,
            }
            state_changed = True
            f_lbl = "Filtre ZAP" if use_filters else "Cisty Pine"
            log_event(f"SHADOW Pine vstup {symbol} [{bar_tf.upper()} · {mode_choice} · {f_lbl}] @ {cl_i:.4f}", persist=False)

    if state_changed:
        save_shadow_trades()


async def run_shadow_pine_simulator_for_symbol(symbol: str, bar_tf: str, exact_fib_close_rule: bool = True):
    await asyncio.to_thread(run_shadow_pine_simulator_for_symbol_sync, symbol, bar_tf, exact_fib_close_rule)


PATTERN_MEMORY: dict[str, dict] = {}
LEARNING_READINESS_TARGET_PCT = 80.0
READINESS_FULL_TRADES_BENCHMARK = 200
MIN_MATURE_TRADES_FOR_AI = 30
MIN_MATURE_ACC_FOR_AI = 55.0
_LAST_PERIODIC_TRAIN_TS = 0.0


def _pattern_context_key(tf_str: str | None = None, mode_str: str | None = None) -> str:
    tf_part = str(tf_str or CURRENT_TIMEFRAME or "15M").upper().strip()
    mode_part = str(mode_str or SETTINGS.get("mode_choice", "FIB") or "FIB").upper().strip()
    return f"{tf_part}_{mode_part}"


def _ensure_context_pattern_bucket(ctx_key: str) -> dict:
    if ctx_key not in PATTERN_MEMORY or not isinstance(PATTERN_MEMORY[ctx_key], dict):
        PATTERN_MEMORY[ctx_key] = {
            "buy_patterns": {},
            "sell_patterns": {},
            "total_records": 0,
            "wins": 0,
            "losses": 0,
        }
    bucket = PATTERN_MEMORY[ctx_key]
    bucket.setdefault("buy_patterns", {})
    bucket.setdefault("sell_patterns", {})
    bucket["total_records"] = int(bucket.get("total_records", 0))
    bucket["wins"] = int(bucket.get("wins", 0))
    bucket["losses"] = int(bucket.get("losses", 0))
    return bucket


def _build_entry_pattern_signature(features: list[float] | None, tf_str: str, mode_str: str) -> str:
    regime_lbl = "SIDEWAYS" if IS_SIDEWAYS_MARKET else str(MARKET_REGIME).upper()
    if not features or len(features) < 6:
        return f"{str(tf_str).upper()}|{str(mode_str).upper()}|{regime_lbl}"
    mom_dir = "UP" if safe_float(features[2]) >= 0 else "DN"
    vol_dir = "HI" if safe_float(features[1]) >= 0 else "LO"
    ha_dir = "GRN" if safe_float(features[5]) >= 0 else "RED"
    return f"{str(tf_str).upper()}|{str(mode_str).upper()}|{regime_lbl}|OSC:{mom_dir}|VOL:{vol_dir}|HA:{ha_dir}"


def _build_exit_pattern_signature(reason: str, tf_str: str, mode_str: str) -> str:
    r_clean = str(reason or "EXIT").strip()
    return f"{str(tf_str).upper()}|{str(mode_str).upper()}|EXIT:{r_clean}"


def record_trade_pattern_experience(
    symbol: str,
    pnl_pct: float,
    pnl_usdc: float,
    exit_reason: str,
    features: list[float] | None,
    tf_str: str | None = None,
    mode_str: str | None = None,
):
    tf_use = str(tf_str or CURRENT_TIMEFRAME).upper().strip()
    mode_use = str(mode_str or SETTINGS.get("mode_choice", "FIB")).upper().strip()
    ctx_key = _pattern_context_key(tf_use, mode_use)
    bucket = _ensure_context_pattern_bucket(ctx_key)

    buy_sig = _build_entry_pattern_signature(features, tf_use, mode_use)
    sell_sig = _build_exit_pattern_signature(exit_reason, tf_use, mode_use)
    is_win = safe_float(pnl_usdc) > 0
    pnl_v = safe_float(pnl_usdc)
    pct_v = safe_float(pnl_pct)

    b_rec = bucket["buy_patterns"].setdefault(buy_sig, {"count": 0, "wins": 0, "losses": 0, "sum_pnl": 0.0, "sum_pct": 0.0})
    b_rec["count"] = int(b_rec.get("count", 0)) + 1
    b_rec["wins"] = int(b_rec.get("wins", 0)) + (1 if is_win else 0)
    b_rec["losses"] = int(b_rec.get("losses", 0)) + (0 if is_win else 1)
    b_rec["sum_pnl"] = round(safe_float(b_rec.get("sum_pnl")) + pnl_v, 4)
    b_rec["sum_pct"] = round(safe_float(b_rec.get("sum_pct")) + pct_v, 4)

    s_rec = bucket["sell_patterns"].setdefault(sell_sig, {"count": 0, "wins": 0, "losses": 0, "sum_pnl": 0.0, "sum_pct": 0.0})
    s_rec["count"] = int(s_rec.get("count", 0)) + 1
    s_rec["wins"] = int(s_rec.get("wins", 0)) + (1 if is_win else 0)
    s_rec["losses"] = int(s_rec.get("losses", 0)) + (0 if is_win else 1)
    s_rec["sum_pnl"] = round(safe_float(s_rec.get("sum_pnl")) + pnl_v, 4)
    s_rec["sum_pct"] = round(safe_float(s_rec.get("sum_pct")) + pct_v, 4)

    bucket["total_records"] = int(bucket.get("total_records", 0)) + 1
    if is_win:
        bucket["wins"] = int(bucket.get("wins", 0)) + 1
    else:
        bucket["losses"] = int(bucket.get("losses", 0)) + 1


def compute_ai_readiness_info() -> dict:
    ctx_key = _pattern_context_key(CURRENT_TIMEFRAME, SETTINGS.get("mode_choice", "FIB"))
    bucket = _ensure_context_pattern_bucket(ctx_key)
    ctx_trades = int(bucket.get("total_records", 0))
    total_learned = max(int(AI_STATE.get("live_learned_count", 0)), len(AI_LEARNED_TRADES), len(CLOSED_TRADES_HISTORY))
    effective_trades = max(ctx_trades, total_learned)

    sample_progress = min(1.0, effective_trades / float(READINESS_FULL_TRADES_BENCHMARK))
    model_samples = int(AI_STATE.get("samples_count", 0))
    sample_depth_bonus = min(0.15, model_samples / 2000.0)
    raw_readiness_pct = min(100.0, (sample_progress * 0.85 + sample_depth_bonus) * 100.0)
    readiness_pct = round(raw_readiness_pct, 1)

    target_trades_for_80 = int(math.ceil(READINESS_FULL_TRADES_BENCHMARK * (LEARNING_READINESS_TARGET_PCT / 100.0)))
    remaining_trades_to_80 = max(0, target_trades_for_80 - effective_trades)

    is_ready_80 = readiness_pct >= LEARNING_READINESS_TARGET_PCT
    is_mature_for_filter = (effective_trades >= MIN_MATURE_TRADES_FOR_AI) and (safe_float(AI_STATE.get("accuracy_train"), 0.0) >= MIN_MATURE_ACC_FOR_AI)

    if is_ready_80 and is_mature_for_filter:
        advisor_mode = "AKTIVNY PORADCA"
    elif readiness_pct >= 40.0:
        advisor_mode = "DOUCUJE SA (ORIENTACNY TIP)"
    else:
        advisor_mode = "ZBIERA VZORY (LEN POZOROVATEL)"

    top_buy_patterns = []
    for sig_k, rec in sorted(bucket.get("buy_patterns", {}).items(), key=lambda item: int(item[1].get("count", 0)), reverse=True)[:3]:
        cnt = int(rec.get("count", 0))
        w_cnt = int(rec.get("wins", 0))
        wr = round((w_cnt / cnt) * 100.0, 1) if cnt > 0 else 0.0
        top_buy_patterns.append({"pattern": sig_k, "count": cnt, "win_rate": wr, "pnl": round(safe_float(rec.get("sum_pnl")), 2)})

    top_sell_patterns = []
    for sig_k, rec in sorted(bucket.get("sell_patterns", {}).items(), key=lambda item: int(item[1].get("count", 0)), reverse=True)[:3]:
        cnt = int(rec.get("count", 0))
        w_cnt = int(rec.get("wins", 0))
        wr = round((w_cnt / cnt) * 100.0, 1) if cnt > 0 else 0.0
        top_sell_patterns.append({"pattern": sig_k, "count": cnt, "win_rate": wr, "pnl": round(safe_float(rec.get("sum_pnl")), 2)})

    return {
        "context_key": ctx_key,
        "readiness_pct": readiness_pct,
        "target_pct": LEARNING_READINESS_TARGET_PCT,
        "is_ready_80": is_ready_80,
        "is_mature_for_filter": is_mature_for_filter,
        "advisor_mode": advisor_mode,
        "effective_trades": effective_trades,
        "context_trades": ctx_trades,
        "target_trades_for_80": target_trades_for_80,
        "remaining_trades_to_80": remaining_trades_to_80,
        "top_buy_patterns": top_buy_patterns,
        "top_sell_patterns": top_sell_patterns,
    }


def _ensure_parent_dir(file_path: str):
    parent = os.path.dirname(file_path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _pad_or_trim_features(feats: list[float] | None, target_len: int = AI_FEATURE_COUNT) -> list[float] | None:
    if not feats or len(feats) < 6:
        return None
    cleaned = [safe_float(x, 0.0) for x in feats[:target_len]]
    while len(cleaned) < target_len:
        cleaned.append(0.0)
    return cleaned


def save_ai_memory():
    try:
        _ensure_parent_dir(AI_MEMORY_FILE)
        ai_clean = {k: v for k, v in AI_STATE.items() if not k.startswith("_")}
        learned_items = [
            t for t in AI_LEARNED_TRADES
            if t.get("entry_features") and len(t.get("entry_features")) >= 6
        ][:200]
        payload = {
            "saved_at": get_sk_time_str(),
            "ai_state": ai_clean,
            "learned_trades": learned_items,
            "pattern_memory": PATTERN_MEMORY,
        }
        tmp_path = f"{AI_MEMORY_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, AI_MEMORY_FILE)
    except Exception:
        pass


def load_ai_memory():
    global AI_STATE, AI_LEARNED_TRADES, PATTERN_MEMORY
    try:
        if not os.path.exists(AI_MEMORY_FILE):
            return
        with open(AI_MEMORY_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return
        saved_ai = payload.get("ai_state")
        if isinstance(saved_ai, dict):
            for k, v in saved_ai.items():
                if not str(k).startswith("_"):
                    AI_STATE[k] = v
        saved_learned = payload.get("learned_trades")
        if isinstance(saved_learned, list):
            AI_LEARNED_TRADES[:] = saved_learned[:200]
        saved_patterns = payload.get("pattern_memory")
        if isinstance(saved_patterns, dict):
            PATTERN_MEMORY.clear()
            PATTERN_MEMORY.update(saved_patterns)
    except Exception:
        pass


def save_ai_model():
    save_ai_memory()
    save_persistent_data()
    save_shadow_trades()


def save_persistent_data():
    try:
        _ensure_parent_dir(STATE_FILE)
        _prune_old_logs()
        ai_clean = {k: v for k, v in AI_STATE.items() if not k.startswith("_")}
        payload = {
            "settings": SETTINGS,
            "ai_state": ai_clean,
            "active_trades": ACTIVE_TRADES,
            "history": CLOSED_TRADES_HISTORY[:100],
            "logs": SYSTEM_LOGS[:100],
            "log_entries": SYSTEM_LOG_ENTRIES[:100],
            "log_entries_24h": SYSTEM_LOG_24H_ENTRIES[:400],
        }
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
        save_ai_memory()
        save_shadow_trades()
    except Exception:
        pass


def load_persistent_data():
    global SETTINGS, AI_STATE, ACTIVE_TRADES, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
    load_ai_memory()
    load_shadow_trades()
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
        saved_ai = payload.get("ai_state")
        if isinstance(saved_ai, dict):
            for k, v in saved_ai.items():
                if not str(k).startswith("_"):
                    AI_STATE[k] = v
        saved_active = payload.get("active_trades")
        if isinstance(saved_active, dict):
            ACTIVE_TRADES.clear()
            ACTIVE_TRADES.update(saved_active)
        saved_history = payload.get("history")
        if isinstance(saved_history, list):
            CLOSED_TRADES_HISTORY[:] = saved_history[:200]
        if not AI_LEARNED_TRADES and CLOSED_TRADES_HISTORY:
            for t in CLOSED_TRADES_HISTORY:
                if t.get("entry_features") and len(t.get("entry_features")) >= 6:
                    AI_LEARNED_TRADES.append(t)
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


def calc_ema_series(values, length):
    if not values:
        return []
    alpha = 2.0 / (length + 1.0)
    ema = [values[0]]
    for val in values[1:]:
        ema.append(val * alpha + ema[-1] * (1.0 - alpha))
    return ema


def calc_linreg_series(values, length, offset=0):
    n = len(values)
    out = [None] * n
    if length <= 1:
        for i in range(n):
            idx = i - offset
            if 0 <= idx < n:
                out[i] = values[idx]
        return out

    x_vals = list(range(length))
    x_mean = sum(x_vals) / length
    denom = sum((x - x_mean) ** 2 for x in x_vals)

    for i in range(length - 1, n):
        window = values[i - length + 1: i + 1]
        y_mean = sum(window) / length
        num = sum((x_vals[j] - x_mean) * (window[j] - y_mean) for j in range(length))
        slope = num / denom if denom != 0 else 0.0
        intercept = y_mean - slope * x_mean
        out[i] = intercept + slope * (length - 1 - offset)
    return out


def calc_wma_series(values, length):
    n = len(values)
    out = [None] * n
    weights = list(range(1, length + 1))
    w_sum = sum(weights)
    for i in range(length - 1, n):
        window = values[i - length + 1: i + 1]
        if any(v is None for v in window):
            continue
        out[i] = sum(window[j] * weights[j] for j in range(length)) / w_sum
    return out


def get_market_regime_and_sideways_sync(bar_tf: str = "15m") -> tuple[str, bool]:
    try:
        tf_clean = str(bar_tf).lower().strip()
        res = okx_public_request_sync(f"/api/v5/market/candles?instId=BTC-USDC&bar={tf_clean}&limit=50")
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
        if tf_clean in ("5m", "8m", "10m"):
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


def is_bull_market_on_tf_sync(bar_tf: str | None = None) -> tuple[bool, str]:
    tf_clean = (bar_tf or CURRENT_TIMEFRAME).lower().strip()
    regime, sideways = get_market_regime_and_sideways_sync(tf_clean)
    if sideways or str(regime).upper() == "SIDEWAYS":
        return False, f"Bocny trh (SIDEWAYS) na TF {tf_clean.upper()}"
    if str(regime).upper() != "BULL":
        return False, f"Medvedi trh ({regime}) na TF {tf_clean.upper()}"
    return True, "BULL"


async def is_bull_market_on_tf(bar_tf: str | None = None) -> tuple[bool, str]:
    return await asyncio.to_thread(is_bull_market_on_tf_sync, bar_tf)


def check_btc_health_sync() -> bool:
    if not SETTINGS.get("use_btc_filter", False):
        return True
    try:
        res = okx_public_request_sync("/api/v5/market/candles?instId=BTC-USDC&bar=15m&limit=30")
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


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(min(-x, 60.0))
    return z / (1.0 + z)


def _regime_numeric_value() -> float:
    if IS_SIDEWAYS_MARKET or str(MARKET_REGIME).upper() == "SIDEWAYS":
        return 0.0
    if str(MARKET_REGIME).upper() == "BEAR":
        return -0.75
    return 0.75


def extract_ai_features(idx: int, ha_closes, ha_opens, ha_highs, ha_lows, volumes, oscillator, signal_line, close_ema_9, predicted_next, close_ema_50=None):
    cl = ha_closes[idx]
    ema9 = close_ema_9[idx] if (close_ema_9 and close_ema_9[idx] and close_ema_9[idx] > 0) else cl
    dist_ema9_pct = max(-5.0, min(5.0, ((cl - ema9) / ema9) * 100.0)) / 2.5

    vol_win = volumes[max(0, idx - 14): idx + 1]
    avg_vol = (sum(vol_win) / len(vol_win)) if vol_win else 1.0
    rel_vol = max(0.0, min(4.0, (volumes[idx] / avg_vol) if avg_vol > 0 else 1.0)) / 2.0 - 0.5

    osc_win = [abs(x) for x in oscillator[max(0, idx - 19): idx + 1]]
    avg_osc = (sum(osc_win) / len(osc_win)) if osc_win else 1.0
    osc_ratio = max(-2.0, min(4.0, (oscillator[idx] / avg_osc) if avg_osc > 0 else 0.0)) / 2.0

    sig_diff = max(-2.0, min(2.0, ((oscillator[idx] - signal_line[idx]) / avg_osc) if avg_osc > 0 else 0.0))
    pred_diff = max(-2.0, min(2.0, ((predicted_next[idx] - oscillator[idx]) / avg_osc) if avg_osc > 0 else 0.0))

    rng = max(1e-9, ha_highs[idx] - ha_lows[idx])
    body_ratio = max(-1.0, min(1.0, (ha_closes[idx] - ha_opens[idx]) / rng))

    if close_ema_50 and idx < len(close_ema_50) and close_ema_50[idx] and close_ema_50[idx] > 0:
        ema50 = close_ema_50[idx]
        dist_ema50_norm = max(-1.0, min(1.0, (((cl - ema50) / ema50) * 100.0) / 4.0))
    else:
        dist_ema50_norm = 0.0

    atr_win_start = max(0, idx - 13)
    atr_vals = [
        max(0.0, ha_highs[k] - ha_lows[k]) / ha_closes[k] * 100.0
        for k in range(atr_win_start, idx + 1)
        if ha_closes[k] > 0
    ]
    atr_pct = (sum(atr_vals) / len(atr_vals)) if atr_vals else 0.8
    atr_norm = max(-1.0, min(1.0, (atr_pct - 0.8) / 1.2))

    regime_norm = _regime_numeric_value()

    return [
        dist_ema9_pct,
        rel_vol,
        osc_ratio,
        sig_diff,
        pred_diff,
        body_ratio,
        dist_ema50_norm,
        atr_norm,
        regime_norm,
    ]


def describe_ai_factors(feats: list[float] | None) -> str:
    if not feats or len(feats) < 6:
        return "--"
    labels = [
        ("EMA9", feats[0]),
        ("Objem", feats[1]),
        ("Osc", feats[2]),
        ("Sig", feats[3]),
        ("Pred", feats[4]),
        ("Sviecka", feats[5]),
    ]
    if len(feats) >= 9:
        labels.extend([
            ("EMA50", feats[6]),
            ("ATR", feats[7]),
            ("Trh", feats[8]),
        ])
    ranked = sorted(labels, key=lambda item: abs(item[1]), reverse=True)[:3]
    parts = [f"{name}{'+' if val >= 0 else '-'}" for name, val in ranked]
    return ", ".join(parts)


def _build_series_and_signals(candles_raw, mode_choice: str):
    candles = list(reversed(candles_raw))
    closed = candles[:-1]
    n = len(closed)
    if n < 30:
        return None

    ha_closes, ha_opens, ha_highs, ha_lows, volumes = [], [], [], [], []
    for i, c in enumerate(closed):
        o, h, l, cl, v = safe_float(c[1]), safe_float(c[2]), safe_float(c[3]), safe_float(c[4]), safe_float(c[5])
        ha_cl = (o + h + l + cl) / 4.0
        ha_op = (o + cl) / 2.0 if i == 0 else (ha_opens[-1] + ha_closes[-1]) / 2.0
        ha_hi = max(h, ha_op, ha_cl)
        ha_lo = min(l, ha_op, ha_cl)
        ha_closes.append(ha_cl)
        ha_opens.append(ha_op)
        ha_highs.append(ha_hi)
        ha_lows.append(ha_lo)
        volumes.append(v)

    fast_len = max(1, int(SETTINGS.get("fast_len", 5)))
    slow_len = max(1, int(SETTINGS.get("slow_len", 20)))
    signal_len = max(1, int(SETTINGS.get("signal_len", 9)))
    pred_look = max(1, min(10, int(SETTINGS.get("pred_look", 3))))

    vol_dirs = [volumes[i] if ha_closes[i] > ha_opens[i] else -volumes[i] for i in range(n)]
    fast_ma = calc_ema_series(vol_dirs, fast_len)
    slow_ma = calc_ema_series(vol_dirs, slow_len)
    oscillator = [fast_ma[i] - slow_ma[i] for i in range(n)]
    signal_line = calc_ema_series(oscillator, signal_len)
    close_ema_9 = calc_ema_series(ha_closes, 9)
    close_ema_50 = calc_ema_series(ha_closes, 50)
    lr0 = calc_linreg_series(oscillator, pred_look, 0)
    lr1 = calc_linreg_series(oscillator, pred_look, 1)
    raw_slope = [(lr0[i] - lr1[i]) if (lr0[i] is not None and lr1[i] is not None) else None for i in range(n)]
    smooth_slope = calc_wma_series(raw_slope, 3)
    predicted_next = [(oscillator[i] + smooth_slope[i]) if smooth_slope[i] is not None else oscillator[i] for i in range(n)]

    return {
        "n": n,
        "ha_closes": ha_closes,
        "ha_opens": ha_opens,
        "ha_highs": ha_highs,
        "ha_lows": ha_lows,
        "volumes": volumes,
        "oscillator": oscillator,
        "signal_line": signal_line,
        "close_ema_9": close_ema_9,
        "close_ema_50": close_ema_50,
        "predicted_next": predicted_next,
        "mode_choice": mode_choice,
    }


def get_current_ai_features_for_symbol_sync(symbol: str, bar_tf: str = "15m") -> list[float] | None:
    try:
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=90")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 30:
            return None
        mode_choice = str(SETTINGS.get("mode_choice", "FIB")).upper()
        pack = _build_series_and_signals(res["data"], mode_choice)
        if not pack:
            return None
        idx = pack["n"] - 1
        return extract_ai_features(
            idx,
            pack["ha_closes"],
            pack["ha_opens"],
            pack["ha_highs"],
            pack["ha_lows"],
            pack["volumes"],
            pack["oscillator"],
            pack["signal_line"],
            pack["close_ema_9"],
            pack["predicted_next"],
            pack["close_ema_50"],
        )
    except Exception:
        return None


async def get_current_ai_features_for_symbol(symbol: str, bar_tf: str = "15m") -> list[float] | None:
    return await asyncio.to_thread(get_current_ai_features_for_symbol_sync, symbol, bar_tf)


def _collect_symbol_training_samples_sync(symbol: str, bar_tf: str, target_gain_pct: float, stop_loss_pct: float, mode_choice: str) -> list[tuple[list[float], int, float]]:
    res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=250")
    if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 60:
        return []
    pack = _build_series_and_signals(res["data"], mode_choice)
    if not pack:
        return []

    n = pack["n"]
    ha_closes = pack["ha_closes"]
    ha_opens = pack["ha_opens"]
    ha_highs = pack["ha_highs"]
    ha_lows = pack["ha_lows"]
    volumes = pack["volumes"]
    oscillator = pack["oscillator"]
    signal_line = pack["signal_line"]
    close_ema_9 = pack["close_ema_9"]
    close_ema_50 = pack["close_ema_50"]
    predicted_next = pack["predicted_next"]

    pivot_len = max(1, min(10, int(SETTINGS.get("pivot_len", 2))))
    fib_choice = str(SETTINGS.get("fib_choice", "0.786"))
    last_high = None
    last_low = None

    horizon = 12
    samples = []
    for i in range(25, n - horizon):
        if i >= 2 * pivot_len:
            p_idx = i - pivot_len
            left_h = ha_highs[p_idx - pivot_len: p_idx]
            right_h = ha_highs[p_idx + 1: p_idx + pivot_len + 1]
            cand_h = ha_highs[p_idx]
            if all(cand_h > x for x in left_h) and all(cand_h >= x for x in right_h):
                last_high = cand_h

            left_l = ha_lows[p_idx - pivot_len: p_idx]
            right_l = ha_lows[p_idx + 1: p_idx + pivot_len + 1]
            cand_l = ha_lows[p_idx]
            if all(cand_l < x for x in left_l) and all(cand_l <= x for x in right_l):
                last_low = cand_l

        fib_target = None
        if last_high is not None and last_low is not None:
            rng = last_high - last_low
            if fib_choice == "0.50":
                fib_target = last_high - rng * 0.50
            elif fib_choice == "0.618":
                fib_target = last_high - rng * 0.618
            else:
                fib_target = last_high - rng * 0.786

        osc_i = oscillator[i]
        sig_i = signal_line[i]
        pred_i = predicted_next[i]
        cl_i = ha_closes[i]
        ema9_i = close_ema_9[i]

        cond_vol_bull = (osc_i > 0.0) and (osc_i > sig_i) and (pred_i > osc_i)
        cond_vol_cross = (oscillator[i - 1] <= signal_line[i - 1]) and (osc_i > sig_i) and (osc_i > 0.0)
        cond_ema9 = cl_i > ema9_i
        fib_touch = (fib_target is not None) and (ha_lows[i] <= fib_target)
        if mode_choice == "BREAKOUT":
            is_sig = cond_vol_cross or (cond_vol_bull and cond_ema9)
        elif mode_choice == "FIB":
            is_sig = cond_vol_bull and fib_touch
        else:
            is_sig = cond_vol_bull and (cond_vol_cross or cond_ema9)

        if not is_sig or cl_i <= 0:
            continue

        label = 0
        move_magnitude_pct = 0.4
        for j in range(i + 1, i + 1 + horizon):
            chg_pct = ((ha_closes[j] - cl_i) / cl_i) * 100.0
            if chg_pct >= target_gain_pct:
                label = 1
                move_magnitude_pct = max(0.3, abs(chg_pct))
                break
            if chg_pct <= -stop_loss_pct:
                label = 0
                move_magnitude_pct = max(0.4, abs(chg_pct))
                break

        weight = max(0.5, min(1.8, move_magnitude_pct / max(0.4, target_gain_pct)))
        feats = extract_ai_features(
            i,
            ha_closes,
            ha_opens,
            ha_highs,
            ha_lows,
            volumes,
            oscillator,
            signal_line,
            close_ema_9,
            predicted_next,
            close_ema_50,
        )
        samples.append((feats, label, weight))
    return samples


def train_ai_model_from_candles_sync(symbol: str, bar_tf: str = "15m", force: bool = False) -> dict:
    global AI_STATE
    now_ts = time.time()
    if not force and (now_ts - AI_STATE.get("_last_train_ts", 0.0)) < 1800 and AI_STATE.get("samples_count", 0) >= 15:
        return {"ok": True, "samples": AI_STATE["samples_count"], "win_rate": AI_STATE["win_rate_train"]}

    try:
        mode_choice = str(SETTINGS.get("mode_choice", "FIB")).upper()
        if SETTINGS.get("use_fixed_tp", False):
            target_gain_pct = max(0.35, float(SETTINGS.get("fixed_tp_pct", 1.2)))
        else:
            target_gain_pct = max(0.35, float(SETTINGS.get("ttp_trigger_pct", 1.2)))
        stop_loss_pct = max(0.25, float(SETTINGS.get("fixed_sl_pct", 1.5)))

        train_symbols = []
        for cand in [symbol] + list(TOP_LIQUID_SYMBOLS[:5]):
            if cand and cand not in EXCLUDED_SYMBOLS and cand not in train_symbols:
                train_symbols.append(cand)
            if len(train_symbols) >= 5:
                break

        dataset: list[tuple[list[float], int, float]] = []
        used_symbols: list[str] = []
        for sym in train_symbols:
            sym_samples = _collect_symbol_training_samples_sync(sym, bar_tf, target_gain_pct, stop_loss_pct, mode_choice)
            if sym_samples:
                dataset.extend(sym_samples)
                used_symbols.append(sym.split("-")[0])

        if len(dataset) < 10:
            return {"ok": False, "msg": f"Najdenych len {len(dataset)} historickych signalov."}

        weights = [0.0] * AI_FEATURE_COUNT
        bias = 0.0
        lr = 0.045
        reg = 0.08

        for _ in range(45):
            for feats, y, w_sample in dataset:
                z = bias + sum(weights[k] * feats[k] for k in range(AI_FEATURE_COUNT))
                pred_p = _sigmoid(z * 0.65)
                err = (pred_p - y) * w_sample
                for k in range(AI_FEATURE_COUNT):
                    weights[k] -= lr * (err * feats[k] + reg * weights[k])
                bias -= lr * err

        correct = 0
        wins_cnt = 0
        for feats, y, _ in dataset:
            if y == 1:
                wins_cnt += 1
            z = bias + sum(weights[k] * feats[k] for k in range(AI_FEATURE_COUNT))
            pred_cls = 1 if _sigmoid(z * 0.65) >= 0.5 else 0
            if pred_cls == y:
                correct += 1

        acc_pct = round((correct / len(dataset)) * 100.0, 1)
        AI_STATE["weights"] = [round(max(-2.5, min(2.5, w)), 5) for w in weights]
        AI_STATE["bias"] = round(max(-1.5, min(1.5, bias)), 5)
        AI_STATE["samples_count"] = len(dataset)
        AI_STATE["win_rate_train"] = round((wins_cnt / len(dataset)) * 100.0, 1)
        AI_STATE["accuracy_train"] = acc_pct
        AI_STATE["trained_at"] = get_sk_time_str()
        sym_label = ",".join(used_symbols[:3]) if used_symbols else symbol
        AI_STATE["last_symbol"] = f"{sym_label} ({bar_tf.upper()})"
        AI_STATE["_last_train_ts"] = now_ts

        source_trades = AI_LEARNED_TRADES if AI_LEARNED_TRADES else [
            t for t in CLOSED_TRADES_HISTORY if t.get("entry_features") and len(t.get("entry_features")) >= 6
        ]
        for t in reversed(source_trades[:50]):
            t_feats = _pad_or_trim_features(t.get("entry_features"), AI_FEATURE_COUNT)
            if t_feats:
                pnl_val = safe_float(t.get("pnl_usdc"))
                pnl_pct_val = abs(safe_float(t.get("pnl_pct"), 0.5))
                y_real = 1.0 if pnl_val > 0 else 0.0
                trade_w = max(0.35, min(1.8, pnl_pct_val / 0.6))
                for _ in range(2):
                    z = AI_STATE["bias"] + sum(AI_STATE["weights"][k] * t_feats[k] for k in range(AI_FEATURE_COUNT))
                    err = (_sigmoid(z * 0.65) - y_real) * trade_w
                    for k in range(AI_FEATURE_COUNT):
                        AI_STATE["weights"][k] -= 0.04 * (err * t_feats[k] + 0.08 * AI_STATE["weights"][k])
                    AI_STATE["bias"] -= 0.04 * err
                AI_STATE["weights"] = [round(max(-2.5, min(2.5, w)), 5) for w in AI_STATE["weights"]]
                AI_STATE["bias"] = round(max(-1.5, min(1.5, AI_STATE["bias"])), 5)

        if source_trades:
            AI_STATE["live_learned_count"] = max(int(AI_STATE.get("live_learned_count", 0)), len(source_trades))
            AI_STATE["live_wins_count"] = max(
                int(AI_STATE.get("live_wins_count", 0)),
                sum(1 for t in source_trades if safe_float(t.get("pnl_usdc")) > 0),
            )

        save_ai_model()

        live_cnt = int(AI_STATE.get("live_learned_count", 0))
        live_wins = int(AI_STATE.get("live_wins_count", 0))
        live_losses = max(0, live_cnt - live_wins)
        log_event(
            f"AI model natrenovany na [{', '.join(used_symbols)}] [{bar_tf.upper()}]: {len(dataset)} vzoriek (TP {target_gain_pct:.1f}% / SL {stop_loss_pct:.1f}%) | "
            f"Ulozene obchody: {live_cnt} ({live_wins}W/{live_losses}L) | Presnost: {acc_pct}%."
        )
        return {
            "ok": True,
            "samples": len(dataset),
            "win_rate": AI_STATE["win_rate_train"],
            "accuracy": acc_pct,
            "live_learned_count": live_cnt,
            "live_wins_count": live_wins,
            "live_losses_count": live_losses,
        }
    except Exception as e:
        return {"ok": False, "msg": str(e)}


async def train_ai_model_from_candles(symbol: str, bar_tf: str = "15m", force: bool = False) -> dict:
    return await asyncio.to_thread(train_ai_model_from_candles_sync, symbol, bar_tf, force)


def predict_ai_probability(feats: list[float] | None) -> float | None:
    if AI_STATE.get("samples_count", 0) < 10:
        return None
    aligned_feats = _pad_or_trim_features(feats, AI_FEATURE_COUNT)
    if not aligned_feats:
        return None
    w = list(AI_STATE.get("weights", [0.0] * AI_FEATURE_COUNT))
    while len(w) < AI_FEATURE_COUNT:
        w.append(0.0)
    b = float(AI_STATE.get("bias", 0.0))
    z = b + sum(safe_float(w[k]) * aligned_feats[k] for k in range(AI_FEATURE_COUNT))
    raw_prob = _sigmoid(z * 0.65)
    clamped = max(0.08, min(0.88, raw_prob))
    return round(clamped, 3)


def learn_from_closed_trade(features: list[float] | None, pnl_usdc: float, trade_style: str = "SCALPING", pnl_pct: float | None = None, persist: bool = False):
    global AI_STATE
    aligned_feats = _pad_or_trim_features(features, AI_FEATURE_COUNT)
    if not aligned_feats:
        return
    y = 1.0 if pnl_usdc > 0 else 0.0
    mag_pct = abs(safe_float(pnl_pct, 0.5)) if pnl_pct is not None else 0.5
    sample_weight = max(0.35, min(1.8, mag_pct / 0.6))

    weights = list(AI_STATE.get("weights", [0.0] * AI_FEATURE_COUNT))
    while len(weights) < AI_FEATURE_COUNT:
        weights.append(0.0)
    bias = float(AI_STATE.get("bias", 0.0))
    lr = 0.045
    reg = 0.08

    for _ in range(2):
        z = bias + sum(safe_float(weights[k]) * aligned_feats[k] for k in range(AI_FEATURE_COUNT))
        pred_p = _sigmoid(z * 0.65)
        err = (pred_p - y) * sample_weight
        for k in range(AI_FEATURE_COUNT):
            weights[k] = max(-2.5, min(2.5, safe_float(weights[k]) - lr * (err * aligned_feats[k] + reg * safe_float(weights[k]))))
        bias = max(-1.5, min(1.5, bias - lr * err))

    live_cnt = int(AI_STATE.get("live_learned_count", 0)) + 1
    live_wins = int(AI_STATE.get("live_wins_count", 0)) + (1 if pnl_usdc > 0 else 0)
    AI_STATE["weights"] = [round(x, 5) for x in weights]
    AI_STATE["bias"] = round(bias, 5)
    AI_STATE["live_learned_count"] = live_cnt
    AI_STATE["live_wins_count"] = live_wins
    AI_STATE["trained_at"] = get_sk_time_str()
    if persist:
        save_ai_model()
    log_event(
        f"AI sa doucilo [{trade_style}] ({'ZISK' if pnl_usdc > 0 else 'STRATA'} {pnl_usdc:+.2f} $, vaha {sample_weight:.2f}x) | Ulozenych obchodov: {live_cnt} ({live_wins}W)",
        persist=False,
    )


def evaluate_pine_strategy_sync(symbol: str, bar_tf: str = "15m", bull_ok_override: tuple[bool, str] | None = None, exit_only_for_active: bool = False):
    global MARKET_SCANNER_CACHE, ACTIVE_TRADES, AI_STATE
    coin_key = symbol.split("-")[0]

    try:
        url = f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=120"
        res = okx_public_request_sync(url)
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 30:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol, "price": 0.0, "oscillator": 0.0,
                "momentum": "SLABE", "impulse": "CAKA", "trade_status": "---",
                "be_status": "VYPNUTY", "ttp_status": "VYPNUTY", "ts_status": "VYPNUTY",
                "ai_score": "--", "ai_factors": "--", "exec_signal": "CAKAJ", "signal": "CHYBA DAT", "is_green": False
            }
            return {"buy": False, "raw_buy": False, "sell": False, "sell_reason": "", "ai_prob": None, "ai_factors": "--", "block_reason": "", "features": None, "last_closed_price": 0.0, "ha_is_green": False}

        candles = list(reversed(res["data"]))
        closed_candles = candles[:-1]

        ha_closes, ha_opens, ha_highs, ha_lows, volumes = [], [], [], [], []
        for i, c in enumerate(closed_candles):
            o, h, l, cl, v = safe_float(c[1]), safe_float(c[2]), safe_float(c[3]), safe_float(c[4]), safe_float(c[5])
            ha_cl = (o + h + l + cl) / 4.0
            ha_op = (o + cl) / 2.0 if i == 0 else (ha_opens[-1] + ha_closes[-1]) / 2.0
            ha_hi = max(h, ha_op, ha_cl)
            ha_lo = min(l, ha_op, ha_cl)
            ha_closes.append(ha_cl)
            ha_opens.append(ha_op)
            ha_highs.append(ha_hi)
            ha_lows.append(ha_lo)
            volumes.append(v)

        n = len(ha_closes)
        fast_len = max(1, int(SETTINGS.get("fast_len", 5)))
        slow_len = max(1, int(SETTINGS.get("slow_len", 20)))
        signal_len = max(1, int(SETTINGS.get("signal_len", 9)))
        pred_look = max(1, min(10, int(SETTINGS.get("pred_look", 3))))
        pivot_len = max(1, min(10, int(SETTINGS.get("pivot_len", 2))))
        fib_choice = str(SETTINGS.get("fib_choice", "0.786"))
        mode_choice = str(SETTINGS.get("mode_choice", "FIB")).upper()
        require_green_ha_buy = bool(SETTINGS.get("require_green_ha_buy", False))
        require_bull_tf_buy = bool(SETTINGS.get("require_bull_tf_buy", False))
        strict_buy_filter = bool(SETTINGS.get("strict_buy_filter", False))

        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
        fixed_sl_pct = float(SETTINGS.get("fixed_sl_pct", 1.5))
        use_trailing = bool(SETTINGS.get("use_trailing", True))
        trail_pct = float(SETTINGS.get("trail_pct", 1.5))
        use_breakeven = bool(SETTINGS.get("use_breakeven", True))
        be_trigger_pct = float(SETTINGS.get("be_trigger_pct", 1.2))
        use_trailing_tp = bool(SETTINGS.get("use_trailing_tp", True))
        ttp_trigger_pct = float(SETTINGS.get("ttp_trigger_pct", 1.2))
        ttp_callback_pct = float(SETTINGS.get("ttp_callback_pct", 0.4))
        use_ha_exit = bool(SETTINGS.get("use_ha_exit", True))
        ha_exit_consecutive = max(1, min(3, int(SETTINGS.get("ha_exit_consecutive", 1))))
        sell_on_osc_reversal = bool(SETTINGS.get("sell_on_osc_reversal", False))

        vol_dirs = [volumes[i] if ha_closes[i] > ha_opens[i] else -volumes[i] for i in range(n)]
        fast_ma = calc_ema_series(vol_dirs, fast_len)
        slow_ma = calc_ema_series(vol_dirs, slow_len)
        oscillator = [fast_ma[i] - slow_ma[i] for i in range(n)]
        signal_line = calc_ema_series(oscillator, signal_len)
        close_ema_9 = calc_ema_series(ha_closes, 9)
        close_ema_50 = calc_ema_series(ha_closes, 50)

        lr0 = calc_linreg_series(oscillator, pred_look, 0)
        lr1 = calc_linreg_series(oscillator, pred_look, 1)
        raw_slope = [(lr0[i] - lr1[i]) if (lr0[i] is not None and lr1[i] is not None) else None for i in range(n)]
        smooth_slope = calc_wma_series(raw_slope, 3)
        predicted_next = [
            (oscillator[i] + smooth_slope[i]) if smooth_slope[i] is not None else oscillator[i]
            for i in range(n)
        ]

        last_high = None
        last_low = None

        obchod_otvoreny = False
        pine_entry_price = None
        highest_since_buy = 0.0
        breakeven_active = False
        trailing_tp_active = False
        trailing_tp_stop_level = None

        last_bar_buy = False
        last_bar_sell = False
        last_bar_sell_reason = ""
        last_cond_volume_bullish = False
        last_buy_trigger = False
        last_ha_is_green = False
        last_red_ha_blocked = False
        last_effective_stop = None

        for i in range(n):
            if i >= 2 * pivot_len:
                p_idx = i - pivot_len
                left_h = ha_highs[p_idx - pivot_len: p_idx]
                right_h = ha_highs[p_idx + 1: p_idx + pivot_len + 1]
                cand_h = ha_highs[p_idx]
                if all(cand_h > x for x in left_h) and all(cand_h >= x for x in right_h):
                    last_high = cand_h

                left_l = ha_lows[p_idx - pivot_len: p_idx]
                right_l = ha_lows[p_idx + 1: p_idx + pivot_len + 1]
                cand_l = ha_lows[p_idx]
                if all(cand_l < x for x in left_l) and all(cand_l <= x for x in right_l):
                    last_low = cand_l

            fib_target = None
            if last_high is not None and last_low is not None:
                rng = last_high - last_low
                if fib_choice == "0.50":
                    fib_target = last_high - rng * 0.50
                elif fib_choice == "0.618":
                    fib_target = last_high - rng * 0.618
                else:
                    fib_target = last_high - rng * 0.786

            osc_i = oscillator[i]
            sig_i = signal_line[i]
            pred_i = predicted_next[i]
            cl_i = ha_closes[i]
            ema9_i = close_ema_9[i]
            ha_is_green = ha_closes[i] > ha_opens[i]

            cond_volume_bullish = (osc_i > 0.0) and (osc_i > sig_i) and (pred_i > osc_i)
            cond_volume_crossover = (i > 0) and (oscillator[i - 1] <= signal_line[i - 1]) and (osc_i > sig_i) and (osc_i > 0.0)
            cond_ema9 = cl_i > ema9_i
            fib_touch = (fib_target is not None) and (ha_lows[i] <= fib_target)

            breakout_trigger = cond_volume_crossover or (cond_volume_bullish and cond_ema9)
            fib_trigger_cond = cond_volume_bullish and fib_touch
            all_green_condition = cond_volume_bullish and (cond_volume_crossover or cond_ema9)

            if mode_choice == "BREAKOUT":
                base_trigger = breakout_trigger
            elif mode_choice == "FIB":
                base_trigger = fib_trigger_cond
            else:
                base_trigger = all_green_condition

            red_ha_blocked_now = False
            if require_green_ha_buy and base_trigger and (not ha_is_green):
                base_trigger = False
                red_ha_blocked_now = True

            if strict_buy_filter and base_trigger:
                above_prev_high = (i == 0) or (cl_i > ha_highs[i - 1])
                base_trigger = base_trigger and ha_is_green and (cl_i > ema9_i) and above_prev_high

            buy_trigger = base_trigger

            raw_buy = buy_trigger and (not obchod_otvoreny)
            if raw_buy:
                obchod_otvoreny = True
                pine_entry_price = cl_i
                highest_since_buy = cl_i
                breakeven_active = False
                trailing_tp_active = False
                trailing_tp_stop_level = None

            if obchod_otvoreny:
                if cl_i > highest_since_buy:
                    highest_since_buy = cl_i

                if use_breakeven and not breakeven_active:
                    if cl_i >= pine_entry_price * (1.0 + (be_trigger_pct / 100.0)):
                        breakeven_active = True

                if use_trailing_tp:
                    if cl_i >= pine_entry_price * (1.0 + (ttp_trigger_pct / 100.0)):
                        trailing_tp_active = True
                    if trailing_tp_active:
                        trailing_tp_stop_level = highest_since_buy * (1.0 - (ttp_callback_pct / 100.0))

            trail_stop_level = highest_since_buy * (1.0 - (trail_pct / 100.0))
            effective_stop = max(trail_stop_level, pine_entry_price) if (breakeven_active and pine_entry_price is not None) else trail_stop_level

            ha_is_red = ha_closes[i] < ha_opens[i]
            ha_exit_triggered = False
            if use_ha_exit:
                if ha_exit_consecutive == 1:
                    ha_exit_triggered = ha_is_red
                elif ha_exit_consecutive == 2:
                    ha_exit_triggered = (i >= 1) and ha_is_red and (ha_closes[i - 1] < ha_opens[i - 1])
                else:
                    ha_exit_triggered = (i >= 2) and ha_is_red and (ha_closes[i - 1] < ha_opens[i - 1]) and (ha_closes[i - 2] < ha_opens[i - 2])

            osc_cross_down = (
                sell_on_osc_reversal
                and i > 0
                and (
                    ((oscillator[i - 1] >= signal_line[i - 1]) and (osc_i < sig_i))
                    or ((oscillator[i - 1] >= 0.0) and (osc_i < 0.0))
                )
            )

            cond_trail_triggered = use_trailing and obchod_otvoreny and (cl_i < effective_stop)
            cond_ttp_triggered = use_trailing_tp and trailing_tp_active and (trailing_tp_stop_level is not None) and (cl_i <= trailing_tp_stop_level)

            raw_sell = obchod_otvoreny and (cond_trail_triggered or cond_ttp_triggered or ha_exit_triggered or osc_cross_down)
            sell_reason = ""
            if raw_sell:
                if cond_ttp_triggered:
                    sell_reason = "Pine SELL (Trailing TP)"
                elif ha_exit_triggered:
                    sell_reason = f"Pine SELL (HA Exit {ha_exit_consecutive}x)"
                elif osc_cross_down:
                    sell_reason = "Pine SELL (Obrat oscilatora)"
                else:
                    sell_reason = "Pine SELL (Trailing Stop)"

                obchod_otvoreny = False
                pine_entry_price = None
                highest_since_buy = 0.0
                breakeven_active = False
                trailing_tp_active = False
                trailing_tp_stop_level = None

            if i == n - 1:
                last_bar_buy = raw_buy
                last_bar_sell = raw_sell
                last_bar_sell_reason = sell_reason
                last_cond_volume_bullish = cond_volume_bullish
                last_buy_trigger = buy_trigger
                last_ha_is_green = ha_is_green
                last_red_ha_blocked = red_ha_blocked_now
                last_effective_stop = effective_stop

        curr_close = ha_closes[-1]
        curr_osc = oscillator[-1]
        is_in_trade = coin_key in ACTIVE_TRADES

        ha_is_red_now = ha_closes[-1] < ha_opens[-1]
        ha_signal_now = False
        if use_ha_exit:
            if ha_exit_consecutive == 1:
                ha_signal_now = ha_is_red_now
            elif ha_exit_consecutive == 2:
                ha_signal_now = (n >= 2) and ha_is_red_now and (ha_closes[-2] < ha_opens[-2])
            else:
                ha_signal_now = (n >= 3) and ha_is_red_now and (ha_closes[-2] < ha_opens[-2]) and (ha_closes[-3] < ha_opens[-3])

        osc_signal_now = (
            sell_on_osc_reversal
            and n >= 2
            and (
                ((oscillator[-2] >= signal_line[-2]) and (oscillator[-1] < signal_line[-1]))
                or ((oscillator[-2] >= 0.0) and (oscillator[-1] < 0.0))
            )
        )
        pine_sell_signal_now = bool(last_bar_sell or ha_signal_now or osc_signal_now)

        live_exit_now = False
        live_exit_reason = ""
        if is_in_trade:
            ha_is_red_now = ha_closes[-1] < ha_opens[-1]
            ha_live_exit = False
            if use_ha_exit:
                if ha_exit_consecutive == 1:
                    ha_live_exit = ha_is_red_now
                elif ha_exit_consecutive == 2:
                    ha_live_exit = (n >= 2) and ha_is_red_now and (ha_closes[-2] < ha_opens[-2])
                else:
                    ha_live_exit = (n >= 3) and ha_is_red_now and (ha_closes[-2] < ha_opens[-2]) and (ha_closes[-3] < ha_opens[-3])

            osc_live_exit = (
                sell_on_osc_reversal
                and n >= 2
                and (
                    ((oscillator[-2] >= signal_line[-2]) and (oscillator[-1] < signal_line[-1]))
                    or ((oscillator[-2] >= 0.0) and (oscillator[-1] < 0.0))
                )
            )

            if ha_live_exit:
                live_exit_now = True
                live_exit_reason = f"Pine SELL (HA Exit {ha_exit_consecutive}x)"
            elif osc_live_exit:
                live_exit_now = True
                live_exit_reason = "Pine SELL (Obrat oscilatora)"

        feats = extract_ai_features(
            n - 1,
            ha_closes,
            ha_opens,
            ha_highs,
            ha_lows,
            volumes,
            oscillator,
            signal_line,
            close_ema_9,
            predicted_next,
            close_ema_50,
        )
        ai_factors_txt = describe_ai_factors(feats)
        ai_prob = predict_ai_probability(feats)

        final_buy = last_bar_buy
        block_reason = ""
        non_bull_blocked = False

        if not is_in_trade:
            if require_bull_tf_buy:
                if bull_ok_override is not None:
                    bull_ok, bull_msg = bull_ok_override
                else:
                    bull_ok = (not IS_SIDEWAYS_MARKET) and (str(MARKET_REGIME).upper() == "BULL")
                    bull_msg = f"Trh nie je BYCI ({MARKET_REGIME}) na TF {bar_tf.upper()}"
                if not bull_ok:
                    if final_buy:
                        non_bull_blocked = True
                    final_buy = False
                    block_reason = bull_msg

            if require_green_ha_buy and not last_ha_is_green:
                if final_buy or last_red_ha_blocked:
                    last_red_ha_blocked = True
                final_buy = False
                if last_red_ha_blocked:
                    block_reason = "Zakaz nakupu: HA sviecka nie je zelena"

            if final_buy and bool(SETTINGS.get("block_sideways_buy", False)) and IS_SIDEWAYS_MARKET:
                final_buy = False
                block_reason = "Bocny trh (SIDEWAYS)"

            if final_buy and bool(SETTINGS.get("use_anti_chase", False)):
                last_raw = closed_candles[-1]
                raw_o = safe_float(last_raw[1])
                raw_h = safe_float(last_raw[2])
                raw_l = safe_float(last_raw[3])
                raw_c = safe_float(last_raw[4])

                candle_pump_pct = ((raw_c - raw_o) / raw_o * 100.0) if raw_o > 0 else 0.0
                ema9_last = close_ema_9[-1] if close_ema_9[-1] and close_ema_9[-1] > 0 else raw_c
                dist_ema9_pct = ((raw_c - ema9_last) / ema9_last * 100.0) if ema9_last > 0 else 0.0

                c_range = max(1e-9, raw_h - raw_l)
                upper_wick = max(0.0, raw_h - max(raw_o, raw_c))
                wick_ratio = upper_wick / c_range

                max_pump = float(SETTINGS.get("max_candle_pump_pct", 0.9))
                max_ema_dist = float(SETTINGS.get("max_ema9_dist_pct", 0.7))
                max_wick = float(SETTINGS.get("max_upper_wick_ratio", 0.45))

                if candle_pump_pct > max_pump:
                    final_buy = False
                    block_reason = f"Anti-Top: sviecka +{candle_pump_pct:.2f}% > {max_pump:.2f}%"
                elif dist_ema9_pct > max_ema_dist:
                    final_buy = False
                    block_reason = f"Anti-Top: nad EMA9 +{dist_ema9_pct:.2f}% > {max_ema_dist:.2f}%"
                elif wick_ratio > max_wick:
                    final_buy = False
                    block_reason = f"Anti-Top: horny knot {wick_ratio*100:.0f}% > {max_wick*100:.0f}%"

            min_rel_vol = float(SETTINGS.get("min_rel_volume", 0.0))
            if final_buy and min_rel_vol > 0:
                vol_win = volumes[max(0, n - 15): n - 1]
                avg_v = (sum(vol_win) / len(vol_win)) if vol_win else 0.0
                rel_v = (volumes[-1] / avg_v) if avg_v > 0 else 1.0
                if rel_v < min_rel_vol:
                    final_buy = False
                    block_reason = f"Nizky objem ({rel_v:.2f}x < {min_rel_vol:.2f}x)"

            if final_buy and bool(SETTINGS.get("use_ai_filter", False)):
                if AI_STATE.get("samples_count", 0) < 10:
                    train_ai_model_from_candles_sync(symbol, bar_tf=bar_tf, force=False)
                    feats = extract_ai_features(
                        n - 1,
                        ha_closes,
                        ha_opens,
                        ha_highs,
                        ha_lows,
                        volumes,
                        oscillator,
                        signal_line,
                        close_ema_9,
                        predicted_next,
                        close_ema_50,
                    )
                    ai_factors_txt = describe_ai_factors(feats)
                    ai_prob = predict_ai_probability(feats)

                readiness_info = compute_ai_readiness_info()
                min_prob = float(SETTINGS.get("ai_min_prob", 0.38))
                if not readiness_info.get("is_mature_for_filter", False):
                    AI_STATE["passed_count"] = AI_STATE.get("passed_count", 0) + 1
                elif ai_prob is not None and ai_prob < min_prob:
                    final_buy = False
                    block_reason = f"AI skore {ai_prob*100:.1f}% < {min_prob*100:.1f}% [{ai_factors_txt}]"
                    AI_STATE["blocked_count"] = AI_STATE.get("blocked_count", 0) + 1
                else:
                    AI_STATE["passed_count"] = AI_STATE.get("passed_count", 0) + 1

        if ai_prob is not None and (final_buy or bool(SETTINGS.get("use_ai_filter", False))):
            AI_STATE["last_prob"] = ai_prob
            AI_STATE["last_factors"] = ai_factors_txt

        momentum_str = "SILNE" if last_cond_volume_bullish else "SLABE"
        impuls_active = last_buy_trigger or is_in_trade
        impulse_str = "AKTIVNY (V TRHU)" if impuls_active else ("CERVENA HA" if (not last_ha_is_green and require_green_ha_buy) else "CAKA")

        if is_in_trade:
            t_ref = ACTIVE_TRADES[coin_key]
            trade_status_txt = f"{t_ref['entry_price']:.4f}"
            be_status_txt = f"{t_ref['entry_price']:.4f}" if (use_breakeven and t_ref.get("be_active", False)) else ("CAKA" if use_breakeven else "VYPNUTY")
            ttp_stop_live = t_ref.get("ttp_stop_price")
            ttp_status_txt = f"{ttp_stop_live:.4f}" if (use_trailing_tp and t_ref.get("ttp_active", False) and ttp_stop_live) else ("V TRHU" if use_trailing_tp else "VYPNUTY")
            if bool(t_ref.get("use_fixed_sl", False)) and safe_float(t_ref.get("fixed_sl_price"), 0.0) > 0:
                ts_status_txt = f"SL {safe_float(t_ref.get('fixed_sl_price')):.4f} (-{safe_float(t_ref.get('fixed_sl_pct'), fixed_sl_pct)}%)"
            elif use_trailing and safe_float(t_ref.get("trail_stop_price"), 0.0) > 0:
                ts_status_txt = f"TS {safe_float(t_ref.get('trail_stop_price')):.4f}"
            else:
                ts_status_txt = "VYPNUTY"
        else:
            trade_status_txt = "---"
            be_status_txt = "VYPNUTY"
            ttp_status_txt = "VYPNUTY"
            if use_fixed_sl:
                ts_status_txt = f"Fixny SL -{fixed_sl_pct}%"
            elif use_trailing:
                ts_status_txt = f"TS -{trail_pct}%"
            else:
                ts_status_txt = "VYPNUTY"

        ai_score_txt = f"{ai_prob*100:.1f}%" if ai_prob is not None else ("UCI SA" if SETTINGS.get("use_ai_filter", False) else "OFF")

        if final_buy and not is_in_trade:
            exec_signal_str = f"NAKUPIT ({mode_choice})"
        elif non_bull_blocked and not is_in_trade:
            exec_signal_str = f"BLOK: NIE JE BYCI ({MARKET_REGIME})"
        elif last_red_ha_blocked and not is_in_trade:
            exec_signal_str = "BLOK: CERVENA HA"
        elif last_bar_buy and not final_buy and not is_in_trade:
            exec_signal_str = f"BLOK ({block_reason})"
        elif live_exit_now and is_in_trade:
            exec_signal_str = "PREDAT (SELL)"
        elif is_in_trade:
            exec_signal_str = "DRZAT"
        else:
            exec_signal_str = "CAKAJ"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": curr_close,
            "oscillator": round(curr_osc, 2),
            "momentum": momentum_str,
            "impulse": impulse_str,
            "trade_status": trade_status_txt,
            "be_status": be_status_txt,
            "ttp_status": ttp_status_txt,
            "ts_status": ts_status_txt,
            "ai_score": ai_score_txt,
            "ai_factors": ai_factors_txt,
            "exec_signal": exec_signal_str,
            "signal": "BUY" if final_buy else ("CERVENA HA" if last_red_ha_blocked else ("BLOK" if last_bar_buy else ("SELL" if live_exit_now else ("BULLISH" if last_cond_volume_bullish else "CAKA")))),
            "is_green": final_buy and last_ha_is_green
        }

        last_closed_raw_price = safe_float(closed_candles[-1][4], curr_close)
        return {
            "buy": False if exit_only_for_active else final_buy,
            "raw_buy": False if exit_only_for_active else last_bar_buy,
            "sell": live_exit_now,
            "pine_sell_signal": pine_sell_signal_now,
            "sell_reason": live_exit_reason,
            "ai_prob": ai_prob,
            "ai_factors": ai_factors_txt,
            "block_reason": block_reason,
            "features": feats,
            "last_closed_price": last_closed_raw_price,
            "ha_is_green": last_ha_is_green,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol, "price": 0.0, "oscillator": 0.0,
            "momentum": "SLABE", "impulse": "CAKA", "trade_status": "---",
            "be_status": "VYPNUTY", "ttp_status": "VYPNUTY", "ts_status": "VYPNUTY",
            "ai_score": "--", "ai_factors": "--", "exec_signal": "CAKAJ", "signal": "VYNIMKA", "is_green": False
        }
        return {"buy": False, "raw_buy": False, "sell": False, "sell_reason": "", "ai_prob": None, "ai_factors": "--", "block_reason": "", "features": None, "last_closed_price": 0.0, "ha_is_green": False}


async def evaluate_pine_strategy(symbol: str, bar_tf: str = "15m", bull_ok_override: tuple[bool, str] | None = None, exit_only_for_active: bool = False):
    return await asyncio.to_thread(evaluate_pine_strategy_sync, symbol, bar_tf, bull_ok_override, exit_only_for_active)


async def autonomous_scanner_loop():
    global IS_SIDEWAYS_MARKET, MARKET_REGIME, LAST_SIDEWAYS_ALERT_TS
    await asyncio.sleep(3)
    log_event(f"Autonomny skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov (rezim: {SETTINGS.get('mode_choice')}).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = SETTINGS.get("max_parallel", 1)

            regime_now, sideways_now = await get_market_regime_and_sideways(tf_str)
            MARKET_REGIME = regime_now
            IS_SIDEWAYS_MARKET = sideways_now
            bull_ok, bull_reason = await is_bull_market_on_tf(tf_str)

            now_ts = time.time()
            if sideways_now and bool(SETTINGS.get("block_sideways_buy", False)) and (now_ts - LAST_SIDEWAYS_ALERT_TS >= SIDEWAYS_ALERT_COOLDOWN_SEC):
                LAST_SIDEWAYS_ALERT_TS = now_ts
                log_event(f"POZOR: BOCNY TRH zisteny na TF {CURRENT_TIMEFRAME} - nove nakupy su blokovane podla nastavenia.")
                send_telegram_msg(
                    "<b>POZOR: BOCNY TRH</b>\n"
                    f"<b>TF:</b> {CURRENT_TIMEFRAME}\n"
                    "Blokovanie bocneho trhu je zapnute v nastaveniach."
                )

            for coin_name in list(ACTIVE_TRADES.keys()):
                if coin_name not in ACTIVE_TRADES:
                    continue
                trade = ACTIVE_TRADES[coin_name]
                symbol = trade["market_pair"]
                sig = await evaluate_pine_strategy(symbol, bar_tf=tf_str, bull_ok_override=(bull_ok, bull_reason), exit_only_for_active=True)
                if sig["sell"]:
                    log_event(f"STRATEGIA 'SELL' SIGNAL PRE {symbol} ({sig['sell_reason']}) -> PREDAJ!")
                    await close_trade_position(coin_name, sig["sell_reason"])
                await asyncio.sleep(0.25)

            can_buy_now = (
                IS_BOT_ACTIVE
                and len(ACTIVE_TRADES) < max_allowed
                and (not bool(SETTINGS.get("require_bull_tf_buy", False)) or bull_ok)
                and await check_btc_health()
            )

            if IS_BOT_ACTIVE and len(ACTIVE_TRADES) < max_allowed and bool(SETTINGS.get("require_bull_tf_buy", False)) and not bull_ok:
                log_block_throttled("TRH", f"Nakupy pozastavene: {bull_reason}.", cooldown_sec=180.0)

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue

                coin_name = symbol.split("-")[0]
                now_ts = time.time()
                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    continue

                await run_shadow_pine_simulator_for_symbol(symbol, bar_tf=tf_str, exact_fib_close_rule=True)
                sig = await evaluate_pine_strategy(symbol, bar_tf=tf_str, bull_ok_override=(bull_ok, bull_reason))

                if sig.get("sell", False) or sig.get("pine_sell_signal", False):
                    if WAITING_FOR_SELL_AFTER_EXIT.get(coin_name, False):
                        WAITING_FOR_SELL_AFTER_EXIT[coin_name] = False
                        log_event(f"Signal SELL pre {symbol} zaznamenany -> odomknuty dalsi nakup.")

                if not can_buy_now or len(ACTIVE_TRADES) >= SETTINGS.get("max_parallel", 1) or coin_name in ACTIVE_TRADES:
                    await asyncio.sleep(0.2)
                    continue

                if bool(SETTINGS.get("require_sell_before_rebuy", False)) and WAITING_FOR_SELL_AFTER_EXIT.get(coin_name, False):
                    log_block_throttled(symbol, "Caka na signal SELL po predošlom obchode", cooldown_sec=180.0)
                    await asyncio.sleep(0.2)
                    continue

                if WAIT_FOR_SIGNAL_RESET.get(coin_name, False):
                    if not sig.get("raw_buy", False):
                        WAIT_FOR_SIGNAL_RESET[coin_name] = False
                    else:
                        continue

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < SETTINGS["reentry_cooldown_sec"]):
                    continue

                if sig["buy"]:
                    prob_txt = f" (AI: {sig['ai_prob']*100:.1f}% [{sig.get('ai_factors', '--')}])" if sig.get("ai_prob") is not None else ""
                    log_event(f"STRATEGIA 'BUY' SIGNAL PRE {symbol} [{SETTINGS.get('mode_choice')}]{prob_txt}!")
                    await execute_autonomous_buy(
                        symbol,
                        ai_prob=sig.get("ai_prob"),
                        ai_factors=sig.get("ai_factors", "--"),
                        entry_features=sig.get("features"),
                        signal_close_price=sig.get("last_closed_price", 0.0),
                        ha_is_green=sig.get("ha_is_green", False),
                    )
                elif sig.get("block_reason"):
                    log_block_throttled(symbol, sig["block_reason"], cooldown_sec=180.0)

                await asyncio.sleep(0.3)
            global _LAST_PERIODIC_TRAIN_TS
            if IS_BOT_ACTIVE and (time.time() - _LAST_PERIODIC_TRAIN_TS >= 1800.0):
                _LAST_PERIODIC_TRAIN_TS = time.time()
                seed_sym = TOP_LIQUID_SYMBOLS[0] if TOP_LIQUID_SYMBOLS else "SOL-USDC"
                await train_ai_model_from_candles(seed_sym, bar_tf=tf_str, force=False)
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


async def execute_autonomous_buy(okx_symbol: str, ai_prob: float | None = None, ai_factors: str = "--", entry_features: list[float] | None = None, signal_close_price: float = 0.0, ha_is_green: bool = False):
    global ACTIVE_TRADES, LAST_TRADE_TIME
    async with trade_lock:
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0]
        now_ts = time.time()
        max_allowed = SETTINGS.get("max_parallel", 1)

        if coin_name in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_allowed:
            return

        if bool(SETTINGS.get("require_bull_tf_buy", False)):
            bull_ok, bull_reason = await is_bull_market_on_tf(CURRENT_TIMEFRAME.lower())
            if not bull_ok:
                log_event(f"Nakup {okx_symbol} zablokovany: {bull_reason}.")
                return

        if bool(SETTINGS.get("require_green_ha_buy", False)) and not ha_is_green:
            chk = await evaluate_pine_strategy(okx_symbol, bar_tf=CURRENT_TIMEFRAME.lower())
            if not chk.get("ha_is_green", False):
                log_event(f"Nakup {okx_symbol} zablokovany: HA sviecka nie je zelena.")
                return

        LAST_TRADE_TIME[coin_name] = now_ts
        stable_ccy = "USDC"

        free_capital = await fetch_account_capital(stable_ccy)
        budget_cap = SETTINGS.get("max_budget_cap", 1000.0)
        allocated_capital_base = free_capital / max_allowed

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
        max_slip_pct = float(SETTINGS.get("max_entry_slip_pct", 0.35))
        if bool(SETTINGS.get("use_anti_chase", False)) and signal_close_price > 0 and current_price > 0:
            slip_above_close_pct = ((current_price - signal_close_price) / signal_close_price) * 100.0
            if slip_above_close_pct > max_slip_pct:
                WAIT_FOR_SIGNAL_RESET[coin_name] = True
                log_event(f"Nakup {okx_symbol} preskoceny: aktualna cena uz utiekla +{slip_above_close_pct:.2f}% nad uzavretie sviecky.")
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

        if entry_features is None:
            entry_features = await get_current_ai_features_for_symbol(okx_symbol, bar_tf=CURRENT_TIMEFRAME.lower())
        if entry_features is not None and (not ai_factors or ai_factors == "--"):
            ai_factors = describe_ai_factors(entry_features)
        if ai_prob is None and entry_features is not None:
            ai_prob = predict_ai_probability(entry_features)

        coin_amount = float(formatted_sz)
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, exit_fee_est, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0
        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
        fixed_sl_pct = float(SETTINGS.get("fixed_sl_pct", 1.5))
        fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None
        use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", False))
        fixed_tp_pct = float(SETTINGS.get("fixed_tp_pct", 1.2))
        fixed_tp_price = current_price * (1.0 + (fixed_tp_pct / 100.0))

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "use_fixed_sl": use_fixed_sl,
            "fixed_sl_price": fixed_sl_price,
            "fixed_sl_pct": fixed_sl_pct,
            "use_fixed_tp": use_fixed_tp,
            "fixed_tp_price": fixed_tp_price,
            "fixed_tp_pct": fixed_tp_pct,
            "be_active": False,
            "ttp_active": False,
            "ttp_stop_price": None,
            "trail_stop_price": None,
            "amount": coin_amount,
            "initial_amount": coin_amount,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "bought_at": get_sk_time_str(),
            "market_pair": okx_symbol,
            "highest_price": current_price,
            "invested_usdc": actual_spent_usdc,
            "entry_fee_usdc": entry_fee_est,
            "est_total_fee_usdc": total_fee_est,
            "gross_pnl_pct": 0.0,
            "gross_pnl_usdc": 0.0,
            "live_pnl_pct": round(init_net_pct, 3),
            "live_pnl_usdc": round(init_net_usdc, 4),
            "tf": CURRENT_TIMEFRAME,
            "ai_prob": ai_prob,
            "ai_factors": ai_factors,
            "entry_features": entry_features,
            "source": "AUTO",
        }
        save_persistent_data()

        sl_info = f" | Fixny SL: -{fixed_sl_pct}% ({fixed_sl_price:.4f})" if (use_fixed_sl and fixed_sl_price) else " | Fixny SL: VYPNUTY"
        tp_info = f" | Fixny TP: +{fixed_tp_pct}% ({fixed_tp_price:.4f})" if use_fixed_tp else ""
        ai_info = f" | AI: {ai_prob*100:.1f}% [{ai_factors}]" if ai_prob is not None else ""
        log_event(f"NAKUP [{SETTINGS.get('mode_choice')}] [{CURRENT_TIMEFRAME}]: {okx_symbol} za {current_price:.4f} {ACTIVE_BALANCE_CCY} | Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}{sl_info}{tp_info}{ai_info}", persist=True)

        inline_keyboard = {
            "inline_keyboard": [
                [
                    {"text": "ZATVORIT VSETKO", "callback_data": "sell_now"},
                    {"text": "PAUZA BOTA", "callback_data": "toggle_bot"}
                ]
            ]
        }
        send_telegram_msg(
            f"<b>NAKUP [{SETTINGS.get('mode_choice')} · TF: {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>Par:</b> {okx_symbol}\n"
            f"<b>Vstup:</b> {current_price:.4f}\n"
            f"<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}\n"
            + (f"<b>AI skore:</b> {ai_prob*100:.1f}% [{ai_factors}]\n" if ai_prob is not None else "")
            + (f"<b>Fixny Stop-Loss:</b> -{fixed_sl_pct}% ({fixed_sl_price:.4f})\n" if (use_fixed_sl and fixed_sl_price) else "")
            + (f"<b>Fixny Take Profit:</b> +{fixed_tp_pct}% ({fixed_tp_price:.4f})\n" if use_fixed_tp else "")
            + "<b>Vystup:</b> podla nastaveni v APEX (TTP / TS / BE / Fixny SL / HA Exit)",
            reply_markup=inline_keyboard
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
            curr_p = safe_float(ticker_res["data"][0]["last"]) if ticker_res.get("code") == "0" and ticker_res.get("data") else trade.get("current_price", trade["entry_price"])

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
                    log_event(f"Predaj {symbol} zlyhal {fail_cnt}x ({sell_res.get('msg')}) - uvolnujem poziciu, aby neblokovala sloty.", persist=True)
                    del ACTIVE_TRADES[coin]
                    LAST_TRADE_TIME[coin] = time.time()
                    save_persistent_data()
                else:
                    log_event(f"Predaj {symbol} vratil chybu z OKX Demo ({sell_res.get('msg')}) - pokus #{fail_cnt}/10 (dalsi o 30s).", persist=True)
                return

            sell_ok = True
            gross_pnl_pct = ((curr_p - trade["entry_price"]) / trade["entry_price"]) * 100.0
            invested = trade.get("invested_usdc", trade["amount"] * trade["entry_price"])
            gross_pnl_usdc = invested * (gross_pnl_pct / 100.0)
            exit_val_usdc = max(0.0, invested + gross_pnl_usdc)
            _, _, total_fee_usdc = calc_simulated_fee_metrics(invested, exit_val_usdc)
            pnl_usdc = gross_pnl_usdc - total_fee_usdc
            pnl_pct = (pnl_usdc / invested * 100.0) if invested > 0 else 0.0
            result_square = "🟩" if pnl_usdc >= 0 else "🟥"

            feats = trade.get("entry_features")
            if not feats:
                feats = await get_current_ai_features_for_symbol(symbol, bar_tf=str(trade.get("tf", CURRENT_TIMEFRAME)).lower())

            t_style = classify_trade_style(trade.get("tf", CURRENT_TIMEFRAME), trade.get("source", "AUTO"))
            record_closed_trade(
                symbol,
                pnl_pct,
                pnl_usdc,
                reason,
                feats,
                trade_style=t_style,
                gross_pnl_pct=gross_pnl_pct,
                gross_pnl_usdc=gross_pnl_usdc,
                fee_usdc=total_fee_usdc,
                persist=False,
            )
            learn_from_closed_trade(feats, pnl_usdc, trade_style=t_style, pnl_pct=pnl_pct, persist=False)
            LAST_TRADE_TIME[coin] = time.time()
            WAIT_FOR_SIGNAL_RESET[coin] = True
            if "SELL" in str(reason).upper():
                WAITING_FOR_SELL_AFTER_EXIT[coin] = False
            else:
                WAITING_FOR_SELL_AFTER_EXIT[coin] = True

            fee_log_txt = f" | Hruby: {gross_pnl_usdc:+.2f}$ | Poplatky: -{total_fee_usdc:.2f}$" if SETTINGS.get("simulate_fees", True) else ""
            log_event(f"{result_square} Uzavreta pozicia ({reason}) pre {symbol} | Cisty PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $){fee_log_txt}", persist=False)
            send_telegram_msg(
                f"{result_square} <b>UZAVRETA POZICIA ({reason})</b>\n"
                f"<b>Par:</b> {symbol}\n"
                f"<b>Cisty PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)"
                + (f"\n<b>Hruby PnL / Poplatky:</b> {gross_pnl_usdc:+.2f}$ / -{total_fee_usdc:.2f}$" if SETTINGS.get("simulate_fees", True) else "")
            )
        except Exception as e:
            log_event(f"Chyba pri zatvarani {symbol}: {e}")
        finally:
            if sell_ok and coin in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin]
                save_persistent_data()


async def fixed_stoploss_monitor_loop():
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(3)
    while True:
        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                max_p = SETTINGS.get("max_parallel", 1)
                mode_lbl = SETTINGS.get("mode_choice", "FIB")
                sl_txt = f" | Fixny SL: -{SETTINGS.get('fixed_sl_pct', 1.5)}%" if SETTINGS.get("use_fixed_sl", False) else " | Fixny SL: OFF"
                tp_txt = f" | Fixny TP: +{SETTINGS.get('fixed_tp_pct', 1.2)}%" if SETTINGS.get("use_fixed_tp", False) else ""
                ai_txt = f" | AI >= {SETTINGS.get('ai_min_prob', 0.38)*100:.0f}%" if SETTINGS.get("use_ai_filter", False) else ""
                CURRENT_STAGE = f"STAV: Bot aktivny ({mode_lbl} · Max {max_p}x{sl_txt}{tp_txt}{ai_txt}). Cakam na BUY/SELL..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
            await asyncio.sleep(4)
            continue

        try:
            use_be = bool(SETTINGS.get("use_breakeven", True))
            be_trig = float(SETTINGS.get("be_trigger_pct", 1.2))
            use_ts = bool(SETTINGS.get("use_trailing", True))
            ts_pct = float(SETTINGS.get("trail_pct", 1.5))
            use_ttp = bool(SETTINGS.get("use_trailing_tp", True))
            ttp_trig = float(SETTINGS.get("ttp_trigger_pct", 1.2))
            ttp_cb = float(SETTINGS.get("ttp_callback_pct", 0.4))

            for coin in list(ACTIVE_TRADES.keys()):
                if coin not in ACTIVE_TRADES:
                    continue
                trade = ACTIVE_TRADES[coin]
                symbol = trade["market_pair"]

                ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
                if ticker_res.get("code") == "0" and ticker_res.get("data"):
                    current_price = safe_float(ticker_res["data"][0]["last"])
                else:
                    current_price = trade["entry_price"]

                if coin not in ACTIVE_TRADES:
                    continue

                if current_price > 0:
                    trade["current_price"] = current_price
                    if current_price > trade["highest_price"]:
                        trade["highest_price"] = current_price

                    entry_p = trade["entry_price"]
                    highest_p = trade["highest_price"]
                    gross_pnl_pct = ((current_price - entry_p) / entry_p) * 100.0
                    invested = trade.get("invested_usdc", trade["amount"] * entry_p)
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
                    fixed_sl_pct_now = float(SETTINGS.get("fixed_sl_pct", trade.get("fixed_sl_pct", 1.5)))
                    fixed_sl_price_now = entry_p * (1.0 - (fixed_sl_pct_now / 100.0))
                    trade["use_fixed_sl"] = use_fixed_sl_now
                    trade["fixed_sl_pct"] = fixed_sl_pct_now
                    trade["fixed_sl_price"] = fixed_sl_price_now

                    use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", False))
                    fixed_tp_pct = float(SETTINGS.get("fixed_tp_pct", trade.get("fixed_tp_pct", 1.2)))
                    fixed_tp_price = entry_p * (1.0 + (fixed_tp_pct / 100.0))
                    trade["use_fixed_tp"] = use_fixed_tp
                    trade["fixed_tp_pct"] = fixed_tp_pct
                    trade["fixed_tp_price"] = fixed_tp_price

                    sl_stage = f" | Fixny SL: -{fixed_sl_pct_now}%" if use_fixed_sl_now else ""
                    tp_stage = f" | Fixny TP: +{fixed_tp_pct}%" if use_fixed_tp else ""
                    CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%){sl_stage}{tp_stage}"

                    if use_fixed_sl_now and current_price <= fixed_sl_price_now:
                        await close_trade_position(coin, f"Fixny Stop-Loss (-{fixed_sl_pct_now}%)")
                        continue

                    if use_fixed_tp and current_price >= fixed_tp_price:
                        if not trade.get("tp_goal_reached", False):
                            trade["tp_goal_reached"] = True
                            if use_be:
                                trade["be_active"] = True
                            if use_ttp:
                                if not trade.get("ttp_active", False):
                                    trade["ttp_active"] = True
                                    trade["ttp_stop_price"] = highest_p * (1.0 - (ttp_cb / 100.0))
                                log_event(f"Ciel TP (+{fixed_tp_pct}%) dosiahnuty pre {symbol} -> uzamknute a pokracuje TTP (odstup {ttp_cb}%)!")
                            else:
                                await close_trade_position(coin, f"Fixny Take-Profit (+{fixed_tp_pct}%)")
                                continue

                    if use_be and not trade.get("be_active", False):
                        if current_price >= entry_p * (1.0 + (be_trig / 100.0)):
                            trade["be_active"] = True
                            log_event(f"Break-Even aktivovany pre {symbol} pri zisku +{pnl_pct:.2f}% (ochrana vstupu {entry_p:.4f}).")

                    if use_be and trade.get("be_active", False) and current_price <= entry_p:
                        await close_trade_position(coin, "Break-Even Exit (0.00% / ochrana vstupu)")
                        continue

                    if use_ttp:
                        if not trade.get("ttp_active", False) and current_price >= entry_p * (1.0 + (ttp_trig / 100.0)):
                            trade["ttp_active"] = True
                            trade["ttp_stop_price"] = highest_p * (1.0 - (ttp_cb / 100.0))
                            log_event(f"Trailing TP aktivovany pre {symbol} pri +{pnl_pct:.2f}% (odstup {ttp_cb}%).")
                        if trade.get("ttp_active", False):
                            ttp_stop = highest_p * (1.0 - (ttp_cb / 100.0))
                            trade["ttp_stop_price"] = ttp_stop
                            if current_price <= ttp_stop:
                                ttp_reason = (
                                    f"Fixny TP (+{fixed_tp_pct}%) -> Trailing TP (-{ttp_cb}% z maxima)"
                                    if trade.get("tp_goal_reached", False)
                                    else f"Trailing Take-Profit (-{ttp_cb}% z maxima)"
                                )
                                await close_trade_position(coin, ttp_reason)
                                continue

                    if use_ts and highest_p > entry_p:
                        ts_stop = highest_p * (1.0 - (ts_pct / 100.0))
                        if use_be and trade.get("be_active", False):
                            ts_stop = max(ts_stop, entry_p)
                        trade["trail_stop_price"] = ts_stop
                        if current_price <= ts_stop:
                            await close_trade_position(coin, f"Trailing Stop (-{ts_pct}% z maxima)")
                            continue
                    else:
                        trade["trail_stop_price"] = None
        except Exception as e:
            log_event(f"Chyba v monitore rizik: {e}")
        await asyncio.sleep(4)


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
    if SETTINGS.get("use_ai_filter", False) and AI_STATE.get("samples_count", 0) < 10:
        seed_sym = TOP_LIQUID_SYMBOLS[0] if TOP_LIQUID_SYMBOLS else "SOL-USDC"
        await train_ai_model_from_candles(seed_sym, bar_tf=CURRENT_TIMEFRAME.lower(), force=True)
    else:
        save_ai_memory()
    log_event(
        f"Autonomny APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · Rezim: {SETTINGS.get('mode_choice')} · Fixny SL: {'ON' if SETTINGS.get('use_fixed_sl') else 'OFF'}) spusteny | AI pamat: {AI_MEMORY_FILE} | Shadow: {SHADOW_TRADES_FILE}",
        persist=True,
    )
    monitor_task = asyncio.create_task(fixed_stoploss_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · Rezim: {SETTINGS.get('mode_choice')}) pripraveny!")
    try:
        yield
    finally:
        save_persistent_data()
        for task in (monitor_task, scanner_task, updater_task):
            task.cancel()
        await asyncio.gather(monitor_task, scanner_task, updater_task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


def get_pine_settings_dict():
    return {
        "mode_choice": SETTINGS["mode_choice"],
        "require_green_ha_buy": SETTINGS["require_green_ha_buy"],
        "require_bull_tf_buy": SETTINGS.get("require_bull_tf_buy", False),
        "require_sell_before_rebuy": SETTINGS.get("require_sell_before_rebuy", False),
        "strict_buy_filter": SETTINGS["strict_buy_filter"],
        "fast_len": SETTINGS["fast_len"],
        "slow_len": SETTINGS["slow_len"],
        "signal_len": SETTINGS["signal_len"],
        "pred_look": SETTINGS["pred_look"],
        "pivot_len": SETTINGS["pivot_len"],
        "fib_choice": SETTINGS["fib_choice"],
        "use_fixed_sl": SETTINGS.get("use_fixed_sl", False),
        "fixed_sl_pct": SETTINGS["fixed_sl_pct"],
        "use_fixed_tp": SETTINGS["use_fixed_tp"],
        "fixed_tp_pct": SETTINGS["fixed_tp_pct"],
        "use_trailing": SETTINGS["use_trailing"],
        "trail_pct": SETTINGS["trail_pct"],
        "use_breakeven": SETTINGS["use_breakeven"],
        "be_trigger_pct": SETTINGS["be_trigger_pct"],
        "use_trailing_tp": SETTINGS["use_trailing_tp"],
        "ttp_trigger_pct": SETTINGS["ttp_trigger_pct"],
        "ttp_callback_pct": SETTINGS["ttp_callback_pct"],
        "use_ha_exit": SETTINGS["use_ha_exit"],
        "ha_exit_consecutive": SETTINGS["ha_exit_consecutive"],
        "sell_on_osc_reversal": SETTINGS["sell_on_osc_reversal"],
        "block_sideways_buy": SETTINGS["block_sideways_buy"],
        "min_rel_volume": SETTINGS["min_rel_volume"],
        "use_anti_chase": SETTINGS["use_anti_chase"],
        "max_candle_pump_pct": SETTINGS["max_candle_pump_pct"],
        "max_ema9_dist_pct": SETTINGS["max_ema9_dist_pct"],
        "max_upper_wick_ratio": SETTINGS["max_upper_wick_ratio"],
        "max_entry_slip_pct": SETTINGS["max_entry_slip_pct"],
        "use_ai_filter": SETTINGS["use_ai_filter"],
        "ai_min_prob": SETTINGS["ai_min_prob"],
        "simulate_fees": SETTINGS.get("simulate_fees", True),
        "taker_fee_pct": SETTINGS.get("taker_fee_pct", 0.10),
        "shadow_sim_enabled": SETTINGS.get("shadow_sim_enabled", True),
        "shadow_learn_ai": SETTINGS.get("shadow_learn_ai", True),
        "shadow_pine_use_filters": SETTINGS.get("shadow_pine_use_filters", True),
    }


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
            cb = data["callback_query"]
            cb_data = cb.get("data", "")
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
    status_str = "zapnuty (aktivny)" if SETTINGS["use_btc_filter"] else "vypnuty (deaktivovany)"
    log_event(f"BTC Trend Guard filter: {status_str.upper()}", persist=True)
    send_telegram_msg(f"Zmena stavu: BTC Trend Guard filter je teraz {status_str.upper()}.")
    return JSONResponse({"status": "success", "use_btc_filter": SETTINGS["use_btc_filter"]})


@app.post("/api/toggle-compounding")
async def toggle_compounding():
    SETTINGS["compounding_enabled"] = not SETTINGS.get("compounding_enabled", False)
    status_str = "ZAPNUTE (Zlozene urocenie)" if SETTINGS["compounding_enabled"] else "VYPNUTE (Pevny rozpocet)"
    log_event(f"Automaticke reinvestovanie (COMPOUNDING): {status_str.upper()}", persist=True)
    send_telegram_msg(f"Zmena stavu: Auto-Compounding je teraz {status_str}.")
    return JSONResponse({"status": "success", "compounding_enabled": SETTINGS["compounding_enabled"]})


@app.post("/api/set-budget/{amount}")
async def set_budget(amount: int):
    if amount in ALLOWED_BUDGET_CAPS:
        SETTINGS["max_budget_cap"] = float(amount)
        log_event(f"Maximalny rozpocet (strop) zmeneny na: {amount} {ACTIVE_BALANCE_CCY}", persist=True)
        send_telegram_msg(f"Zmena rozpoctu: Maximalny strop pre obchod je teraz {amount} {ACTIVE_BALANCE_CCY}.")
        return JSONResponse({"status": "success", "max_budget_cap": amount})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota rozpoctu."})


@app.post("/api/set-parallel/{count}")
async def set_parallel(count: int):
    if count in [1, 2, 3, 4]:
        SETTINGS["max_parallel"] = count
        log_event(f"Maximalny pocet paralelnych obchodov zmeneny na: {count}", persist=True)
        send_telegram_msg(f"Zmena nastavenia: Bot moze teraz otvorit naraz max. {count} obchody.")
        return JSONResponse({"status": "success", "max_parallel": count})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota."})


@app.post("/api/set-sl/{sl_val}")
async def set_sl(sl_val: float):
    if 0.1 <= sl_val <= 50.0:
        SETTINGS["fixed_sl_pct"] = float(sl_val)
        SETTINGS["use_fixed_sl"] = True
        log_event(f"Fixny Stop-Loss nastaveny na -{sl_val}% a zapnuty.", persist=True)
        send_telegram_msg(f"Zmena Stop-Lossu: Fixny SL je zapnuty na -{sl_val}%.")
        return JSONResponse({"status": "success", "fixed_sl_pct": sl_val, "use_fixed_sl": True})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota SL (povolene 0.1 - 50.0 %)." })


@app.post("/api/set-tf/{tf_val}")
async def set_tf(tf_val: str):
    global CURRENT_TIMEFRAME, MARKET_SCANNER_CACHE, MARKET_REGIME, IS_SIDEWAYS_MARKET
    tf_lower = tf_val.lower()
    if tf_lower in ALLOWED_TIMEFRAMES:
        CURRENT_TIMEFRAME = tf_val.upper()
        MARKET_SCANNER_CACHE.clear()
        regime_now, sideways_now = await get_market_regime_and_sideways(tf_lower)
        MARKET_REGIME = regime_now
        IS_SIDEWAYS_MARKET = sideways_now
        if SETTINGS.get("use_ai_filter", False):
            seed_sym = TOP_LIQUID_SYMBOLS[0] if TOP_LIQUID_SYMBOLS else "SOL-USDC"
            await train_ai_model_from_candles(seed_sym, bar_tf=tf_lower, force=True)
        log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME} (Rezim: {regime_now})", persist=True)
        return JSONResponse({"status": "success", "tf": CURRENT_TIMEFRAME, "market_regime": regime_now})
    return JSONResponse({"status": "error", "message": "Neplatny casovy ramec."})


@app.post("/api/train-ai")
async def api_train_ai():
    seed_sym = TOP_LIQUID_SYMBOLS[0] if TOP_LIQUID_SYMBOLS else "SOL-USDC"
    res = await train_ai_model_from_candles(seed_sym, bar_tf=CURRENT_TIMEFRAME.lower(), force=True)
    if res.get("ok"):
        MARKET_SCANNER_CACHE.clear()
        return JSONResponse({"status": "success", "ai_state": AI_STATE, "details": res})
    return JSONResponse({"status": "error", "message": res.get("msg", "Chyba trenovania AI.")})


@app.post("/api/clean-reset-learning")
async def api_clean_reset_learning():
    global CLOSED_TRADES_HISTORY, AI_LEARNED_TRADES, PATTERN_MEMORY, AI_STATE, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS, SHADOW_OPEN_TRADES, SHADOW_CLOSED_TRADES
    CLOSED_TRADES_HISTORY.clear()
    AI_LEARNED_TRADES.clear()
    PATTERN_MEMORY.clear()
    SHADOW_OPEN_TRADES.clear()
    SHADOW_CLOSED_TRADES.clear()
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOG_24H_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    AI_STATE = {
        "weights": [0.0] * AI_FEATURE_COUNT,
        "bias": 0.0,
        "samples_count": 0,
        "live_learned_count": 0,
        "live_wins_count": 0,
        "win_rate_train": 0.0,
        "accuracy_train": 0.0,
        "trained_at": "--",
        "last_symbol": "--",
        "last_prob": None,
        "last_factors": "--",
        "blocked_count": 0,
        "passed_count": 0,
        "_last_train_ts": 0.0,
    }
    save_persistent_data()
    seed_sym = TOP_LIQUID_SYMBOLS[0] if TOP_LIQUID_SYMBOLS else "SOL-USDC"
    await train_ai_model_from_candles(seed_sym, bar_tf=CURRENT_TIMEFRAME.lower(), force=True)
    log_event("Cisty reset AI pamate, vzorov, shadow obchodov a historie vykonany pre novy zber vzoriek.", persist=True)
    return JSONResponse({"status": "success", "ai_readiness": compute_ai_readiness_info()})


@app.post("/api/clear-logs")
async def api_clear_logs():
    global LAST_LOG_PRUNE_STR
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_LOG_PRUNE_STR = get_sk_time_str()
    log_event("System Execution Logs rucne precistene (24h zaznamy zachovane).", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/update-pine-settings")
async def update_pine_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        payload = await request.json()
        mode_val = str(payload.get("mode_choice", SETTINGS["mode_choice"])).upper()
        if mode_val not in ["ALL_GREEN", "BREAKOUT", "FIB"]:
            mode_val = "FIB"

        fib_val = str(payload.get("fib_choice", SETTINGS["fib_choice"]))
        if fib_val not in ["0.50", "0.618", "0.786"]:
            fib_val = "0.786"

        SETTINGS["mode_choice"] = mode_val
        SETTINGS["require_green_ha_buy"] = bool(payload.get("require_green_ha_buy", SETTINGS["require_green_ha_buy"]))
        SETTINGS["require_bull_tf_buy"] = bool(payload.get("require_bull_tf_buy", SETTINGS.get("require_bull_tf_buy", False)))
        SETTINGS["require_sell_before_rebuy"] = bool(payload.get("require_sell_before_rebuy", SETTINGS.get("require_sell_before_rebuy", False)))
        SETTINGS["strict_buy_filter"] = bool(payload.get("strict_buy_filter", SETTINGS["strict_buy_filter"]))
        SETTINGS["fast_len"] = max(1, min(200, int(payload.get("fast_len", SETTINGS["fast_len"]))))
        SETTINGS["slow_len"] = max(1, min(300, int(payload.get("slow_len", SETTINGS["slow_len"]))))
        SETTINGS["signal_len"] = max(1, min(200, int(payload.get("signal_len", SETTINGS["signal_len"]))))
        SETTINGS["pred_look"] = max(1, min(10, int(payload.get("pred_look", SETTINGS["pred_look"]))))

        SETTINGS["pivot_len"] = max(1, min(10, int(payload.get("pivot_len", SETTINGS["pivot_len"]))))
        SETTINGS["fib_choice"] = fib_val

        SETTINGS["use_fixed_sl"] = bool(payload.get("use_fixed_sl", SETTINGS.get("use_fixed_sl", False)))
        if "fixed_sl_pct" in payload and payload["fixed_sl_pct"] is not None:
            SETTINGS["fixed_sl_pct"] = max(0.1, min(50.0, float(payload.get("fixed_sl_pct", SETTINGS["fixed_sl_pct"]))))

        SETTINGS["use_fixed_tp"] = bool(payload.get("use_fixed_tp", SETTINGS["use_fixed_tp"]))
        SETTINGS["fixed_tp_pct"] = max(0.1, min(100.0, float(payload.get("fixed_tp_pct", SETTINGS["fixed_tp_pct"]))))

        SETTINGS["use_trailing"] = bool(payload.get("use_trailing", SETTINGS["use_trailing"]))
        SETTINGS["trail_pct"] = max(0.1, min(50.0, float(payload.get("trail_pct", SETTINGS["trail_pct"]))))
        SETTINGS["use_breakeven"] = bool(payload.get("use_breakeven", SETTINGS["use_breakeven"]))
        SETTINGS["be_trigger_pct"] = max(0.05, min(50.0, float(payload.get("be_trigger_pct", SETTINGS["be_trigger_pct"]))))

        SETTINGS["use_trailing_tp"] = bool(payload.get("use_trailing_tp", SETTINGS["use_trailing_tp"]))
        SETTINGS["ttp_trigger_pct"] = max(0.1, min(100.0, float(payload.get("ttp_trigger_pct", SETTINGS["ttp_trigger_pct"]))))
        SETTINGS["ttp_callback_pct"] = max(0.05, min(50.0, float(payload.get("ttp_callback_pct", SETTINGS["ttp_callback_pct"]))))

        SETTINGS["use_ha_exit"] = bool(payload.get("use_ha_exit", SETTINGS["use_ha_exit"]))
        SETTINGS["ha_exit_consecutive"] = max(1, min(3, int(payload.get("ha_exit_consecutive", SETTINGS["ha_exit_consecutive"]))))
        SETTINGS["sell_on_osc_reversal"] = bool(payload.get("sell_on_osc_reversal", SETTINGS["sell_on_osc_reversal"]))

        SETTINGS["block_sideways_buy"] = bool(payload.get("block_sideways_buy", SETTINGS["block_sideways_buy"]))
        SETTINGS["min_rel_volume"] = max(0.0, min(5.0, float(payload.get("min_rel_volume", SETTINGS["min_rel_volume"]))))
        SETTINGS["use_anti_chase"] = bool(payload.get("use_anti_chase", SETTINGS["use_anti_chase"]))
        SETTINGS["max_candle_pump_pct"] = max(0.10, min(5.0, float(payload.get("max_candle_pump_pct", SETTINGS["max_candle_pump_pct"]))))
        SETTINGS["max_ema9_dist_pct"] = max(0.10, min(5.0, float(payload.get("max_ema9_dist_pct", SETTINGS["max_ema9_dist_pct"]))))
        SETTINGS["max_upper_wick_ratio"] = max(0.10, min(0.95, float(payload.get("max_upper_wick_ratio", SETTINGS["max_upper_wick_ratio"]))))
        SETTINGS["max_entry_slip_pct"] = max(0.05, min(5.0, float(payload.get("max_entry_slip_pct", SETTINGS["max_entry_slip_pct"]))))
        SETTINGS["use_ai_filter"] = bool(payload.get("use_ai_filter", SETTINGS["use_ai_filter"]))
        SETTINGS["ai_min_prob"] = max(0.25, min(0.90, float(payload.get("ai_min_prob", SETTINGS["ai_min_prob"]))))
        SETTINGS["simulate_fees"] = bool(payload.get("simulate_fees", SETTINGS.get("simulate_fees", True)))
        if "taker_fee_pct" in payload and payload["taker_fee_pct"] is not None:
            SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(payload.get("taker_fee_pct", SETTINGS.get("taker_fee_pct", 0.10)))))
        if "shadow_sim_enabled" in payload:
            SETTINGS["shadow_sim_enabled"] = bool(payload.get("shadow_sim_enabled"))
        if "shadow_learn_ai" in payload:
            SETTINGS["shadow_learn_ai"] = bool(payload.get("shadow_learn_ai"))
        if "shadow_pine_use_filters" in payload:
            SETTINGS["shadow_pine_use_filters"] = bool(payload.get("shadow_pine_use_filters"))

        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        sl_log = f"-{SETTINGS['fixed_sl_pct']}% (ZAP)" if SETTINGS["use_fixed_sl"] else "VYP"
        log_event(
            f"Nastavenia aktualizovane: Rezim={mode_val} (Fib={fib_val}), ZelenaHA={SETTINGS['require_green_ha_buy']}, "
            f"LenBULL={SETTINGS['require_bull_tf_buy']}, HAExit={SETTINGS['use_ha_exit']}({SETTINGS['ha_exit_consecutive']}x), FixSL={sl_log}, Shadow={SETTINGS['shadow_sim_enabled']}",
            persist=True,
        )
        return JSONResponse({"status": "success", "pine_settings": get_pine_settings_dict()})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/manual-buy/{coin}")
async def manual_buy(coin: str):
    global ACTIVE_TRADES, LAST_TRADE_TIME
    async with trade_lock:
        try:
            if not IS_BOT_ACTIVE:
                return JSONResponse({"status": "error", "message": "Bot je pozastaveny."})

            coin_upper = coin.upper().strip()
            max_allowed = SETTINGS.get("max_parallel", 1)
            if len(ACTIVE_TRADES) >= max_allowed or coin_upper in ACTIVE_TRADES:
                return JSONResponse({"status": "error", "message": "Dosiahnuty limit paralelnych pozicii alebo pozicia uz existuje."})

            okx_symbol = f"{coin_upper}-USDC"
            if okx_symbol in EXCLUDED_SYMBOLS:
                return JSONResponse({"status": "error", "message": f"Par {okx_symbol} je na zozname vylucenych parov."})

            stable_ccy = "USDC"
            free_capital = await fetch_account_capital(stable_ccy)
            budget_cap = SETTINGS.get("max_budget_cap", 1000.0)
            allocated_capital_base = free_capital / max_allowed

            if SETTINGS.get("compounding_enabled", False):
                safe_budget = min(allocated_capital_base * 0.98, allocated_capital_base)
            else:
                safe_budget = min(allocated_capital_base * 0.98, budget_cap)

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

            order_body = json.dumps({
                "instId": okx_symbol, "tdMode": "cash", "side": "buy",
                "ordType": "market", "sz": formatted_sz
            })

            order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            if order_res.get("code") != "0":
                err_msg = order_res.get("msg", "Neznama chyba OKX")
                return JSONResponse({"status": "error", "message": f"OKX odmietlo prikaz ({err_msg})"})

            entry_features = await get_current_ai_features_for_symbol(okx_symbol, bar_tf=CURRENT_TIMEFRAME.lower())
            ai_factors = describe_ai_factors(entry_features) if entry_features is not None else "--"
            ai_prob = predict_ai_probability(entry_features) if entry_features is not None else None

            coin_amount = float(formatted_sz)
            actual_spent_usdc = coin_amount * current_price
            entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
            init_net_usdc = -total_fee_est
            init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0
            use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
            fixed_sl_pct = float(SETTINGS.get("fixed_sl_pct", 1.5))
            fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None
            use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", False))
            fixed_tp_pct = float(SETTINGS.get("fixed_tp_pct", 1.2))
            fixed_tp_price = current_price * (1.0 + (fixed_tp_pct / 100.0))

            ACTIVE_TRADES[coin_upper] = {
                "entry_price": current_price,
                "current_price": current_price,
                "use_fixed_sl": use_fixed_sl,
                "fixed_sl_price": fixed_sl_price,
                "fixed_sl_pct": fixed_sl_pct,
                "use_fixed_tp": use_fixed_tp,
                "fixed_tp_price": fixed_tp_price,
                "fixed_tp_pct": fixed_tp_pct,
                "be_active": False,
                "ttp_active": False,
                "ttp_stop_price": None,
                "trail_stop_price": None,
                "amount": coin_amount,
                "initial_amount": coin_amount,
                "lot_sz": lot_sz,
                "min_sz": min_sz,
                "bought_at": get_sk_time_str(),
                "market_pair": okx_symbol,
                "highest_price": current_price,
                "invested_usdc": actual_spent_usdc,
                "entry_fee_usdc": entry_fee_est,
                "est_total_fee_usdc": total_fee_est,
                "gross_pnl_pct": 0.0,
                "gross_pnl_usdc": 0.0,
                "live_pnl_pct": round(init_net_pct, 3),
                "live_pnl_usdc": round(init_net_usdc, 4),
                "tf": CURRENT_TIMEFRAME,
                "ai_prob": ai_prob,
                "ai_factors": ai_factors,
                "entry_features": entry_features,
                "source": "MANUAL",
            }
            save_persistent_data()
            sl_info = f" | Fixny SL: -{fixed_sl_pct}%" if use_fixed_sl else " | Fixny SL: OFF"
            tp_info = f" | Fixny TP: +{fixed_tp_pct}%" if use_fixed_tp else ""
            ai_info = f" | AI: {ai_prob*100:.1f}% [{ai_factors}]" if ai_prob is not None else ""
            log_event(f"Manualny nakup [{CURRENT_TIMEFRAME}]: {okx_symbol} za {current_price:.4f} | Investicia: {actual_spent_usdc:.2f}${sl_info}{tp_info}{ai_info}", persist=True)
            send_telegram_msg(f"<b>MANUALNY NAKUP [TF: {CURRENT_TIMEFRAME}]</b>\n<b>Par:</b> {okx_symbol}\n<b>Vstup:</b> {current_price:.4f}\n<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}" + (f"\n<b>Fixny SL:</b> -{fixed_sl_pct}%" if use_fixed_sl else "") + (f"\n<b>Fixny TP:</b> +{fixed_tp_pct}%" if use_fixed_tp else ""))

            return JSONResponse({"status": "success", "symbol": okx_symbol})
        except Exception as e:
            return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/sell-coin/{coin}")
async def sell_single_coin(coin: str):
    coin_upper = coin.upper().strip()
    if coin_upper not in ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": f"Pozicia {coin_upper} nie je otvorena."})
    symbol = ACTIVE_TRADES[coin_upper]["market_pair"]
    await close_trade_position(coin_upper, f"Rucny Emergency predaj ({symbol})")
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
    <title>APEX MATRIX_SCALPER_v1_BOT + AI · Quantum Neural Grid</title>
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
            --accent-emerald-dim: rgba(16, 185, 129, 0.14);
            --accent-crimson: #f43f5e;
            --accent-crimson-dim: rgba(244, 63, 94, 0.14);
            --accent-amber: #f59e0b;
            --accent-amber-dim: rgba(245, 158, 11, 0.16);
            --accent-cyan: #22d3ee;
            --accent-cyan-dim: rgba(34, 211, 238, 0.15);
            --accent-violet: #a855f7;
            --accent-violet-dim: rgba(168, 85, 247, 0.15);
            --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
            --font-mono: 'JetBrains Mono', monospace;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html, body {
            background-color: var(--bg-void);
            background-image:
                radial-gradient(circle at 18% 0%, rgba(34, 211, 238, 0.09), transparent 45%),
                radial-gradient(circle at 82% 8%, rgba(168, 85, 247, 0.08), transparent 45%),
                linear-gradient(to right, rgba(34, 211, 238, 0.032) 1px, transparent 1px),
                linear-gradient(to bottom, rgba(34, 211, 238, 0.032) 1px, transparent 1px);
            background-size: 100% 100%, 100% 100%, 36px 36px, 36px 36px;
            color: var(--text-primary);
            font-family: var(--font-sans);
            min-height: 100vh;
            padding: 16px 20px 40px;
            -webkit-font-smoothing: antialiased;
        }
        .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
        .container { max-width: 1460px; width: 100%; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }

        .quantum-panel {
            background: var(--bg-panel);
            backdrop-filter: blur(14px);
            border: 1px solid var(--border-subtle);
            border-radius: 10px;
            position: relative;
            overflow: hidden;
        }
        .quantum-panel::before {
            content: "";
            position: absolute; top: 0; left: 0; right: 0; height: 1px;
            background: linear-gradient(90deg, transparent, rgba(34, 211, 238, 0.45), rgba(168, 85, 247, 0.35), transparent);
            pointer-events: none;
        }

        .desk-header { padding: 14px 18px; display: flex; flex-direction: column; gap: 12px; }
        .header-top { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 14px; }
        .brand-title-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
        .quantum-badge {
            display: inline-flex; align-items: center; gap: 6px;
            padding: 3px 9px; border-radius: 999px;
            background: var(--accent-cyan-dim); border: 1px solid rgba(34, 211, 238, 0.4);
            font-family: var(--font-mono); font-size: 0.63rem; font-weight: 700;
            color: var(--accent-cyan); letter-spacing: 0.08em; text-transform: uppercase;
        }
        .quantum-badge-dot {
            width: 6px; height: 6px; border-radius: 50%;
            background: var(--accent-cyan); box-shadow: 0 0 8px var(--accent-cyan);
        }
        .brand h1 { font-size: 1.15rem; font-weight: 800; color: var(--accent-white); letter-spacing: -0.02em; font-family: var(--font-mono); }
        .telemetry-strip { display: flex; flex-wrap: wrap; gap: 8px 14px; margin-top: 8px; font-size: 0.7rem; color: var(--text-secondary); font-family: var(--font-mono); }
        .telemetry-item { display: inline-flex; align-items: center; gap: 5px; }
        .telemetry-val { color: var(--accent-amber); font-weight: 600; }
        .telemetry-val-cyan { color: var(--accent-cyan); font-weight: 600; }

        .header-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
        .btn {
            background: var(--bg-input); border: 1px solid var(--border-subtle); color: var(--text-primary);
            padding: 6px 11px; font-size: 0.68rem; font-weight: 600; font-family: var(--font-mono);
            cursor: pointer; border-radius: 6px; transition: all 0.15s ease;
            text-transform: uppercase; letter-spacing: 0.04em; display: inline-flex; align-items: center; justify-content: center; gap: 5px;
        }
        .btn:hover { border-color: var(--accent-cyan); background: var(--bg-elevated); color: var(--accent-white); }
        .btn-on { border-color: rgba(16, 185, 129, 0.55); color: var(--accent-emerald); background: var(--accent-emerald-dim); }
        .btn-on:hover { background: rgba(16, 185, 129, 0.22); border-color: var(--accent-emerald); }
        .btn-off { border-color: rgba(100, 116, 139, 0.35); color: var(--text-muted); }
        .btn-active-pill { border-color: var(--accent-cyan) !important; color: var(--accent-cyan) !important; background: var(--accent-cyan-dim) !important; font-weight: 700 !important; }
        .btn-sell { background: linear-gradient(135deg, #f43f5e, #e11d48); color: #ffffff; font-weight: 700; border-color: rgba(244, 63, 94, 0.6); }
        .btn-sell:hover { filter: brightness(1.08); }
        .btn-sell:disabled { opacity: 0.28; cursor: not-allowed; background: var(--bg-input); color: var(--text-muted); border-color: var(--border-subtle); filter: none; }

        .control-ribbon {
            display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
            gap: 10px; padding-top: 10px; border-top: 1px solid var(--border-subtle);
        }
        .ribbon-group { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
        .ribbon-label {
            font-size: 0.62rem; font-weight: 700; text-transform: uppercase;
            letter-spacing: 0.07em; color: var(--text-muted); margin-right: 4px; font-family: var(--font-mono);
        }
        .btn-mini { padding: 4px 8px; font-size: 0.65rem; }
        .custom-buy-box {
            display: inline-flex; align-items: center; gap: 4px;
            border: 1px solid var(--border-strong); padding: 2px 4px 2px 8px;
            border-radius: 6px; background: var(--bg-input);
        }
        .custom-buy-input {
            background: transparent; border: none; color: var(--accent-white);
            font-family: var(--font-mono); font-size: 0.68rem; font-weight: 600;
            width: 58px; outline: none; text-transform: uppercase;
        }
        .custom-buy-input::placeholder { color: var(--text-muted); }

        .status-bar {
            padding: 9px 14px;
            display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
        }
        .status-left { display: flex; align-items: center; gap: 10px; font-family: var(--font-mono); font-size: 0.73rem; font-weight: 600; color: var(--accent-amber); }
        .pulse-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent-emerald); box-shadow: 0 0 10px var(--accent-emerald); animation: pulseGlow 2s infinite; }
        @keyframes pulseGlow { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.55; transform: scale(0.85); } }
        .status-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
        .update-tag { font-family: var(--font-mono); font-size: 0.66rem; color: var(--text-muted); }
        .regime-badge {
            display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px;
            border-radius: 5px; font-family: var(--font-mono); font-size: 0.68rem; font-weight: 700;
            letter-spacing: 0.05em; border: 1px solid var(--border-strong);
        }
        .regime-bull { color: var(--accent-emerald); background: var(--accent-emerald-dim); border-color: rgba(16, 185, 129, 0.45); }
        .regime-bear { color: var(--accent-crimson); background: var(--accent-crimson-dim); border-color: rgba(244, 63, 94, 0.45); }
        .regime-sideways { color: var(--accent-amber); background: var(--accent-amber-dim); border-color: rgba(245, 158, 11, 0.55); }

        .stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
        .stat-card { padding: 13px 16px; }
        .stat-label { font-size: 0.64rem; font-weight: 700; color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.07em; }
        .stat-value { font-family: var(--font-mono); font-size: 1.25rem; font-weight: 700; color: var(--accent-white); margin-top: 5px; }
        .stat-sub { font-family: var(--font-mono); font-size: 0.64rem; color: var(--text-muted); margin-top: 4px; }

        .visual-desk-grid { display: grid; grid-template-columns: 1.48fr 1.22fr; gap: 12px; }
        .visual-card { padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; }
        .visual-header { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
        .visual-title {
            font-family: var(--font-mono); font-size: 0.7rem; font-weight: 700;
            color: var(--accent-white); text-transform: uppercase; letter-spacing: 0.06em;
            display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
        }
        .live-pill {
            font-size: 0.58rem; padding: 2px 7px; border-radius: 999px;
            background: var(--accent-emerald-dim); color: var(--accent-emerald);
            border: 1px solid rgba(16, 185, 129, 0.35); font-weight: 700;
        }
        .cyan-pill {
            font-size: 0.58rem; padding: 2px 7px; border-radius: 999px;
            background: var(--accent-cyan-dim); color: var(--accent-cyan);
            border: 1px solid rgba(34, 211, 238, 0.35); font-weight: 700;
        }
        .violet-pill {
            font-size: 0.58rem; padding: 2px 7px; border-radius: 999px;
            background: var(--accent-violet-dim); color: #d8b4fe;
            border: 1px solid rgba(168, 85, 247, 0.38); font-weight: 700;
        }

        .chart-canvas-wrap {
            position: relative; width: 100%; height: 252px;
            background: #03060f; border: 1px solid var(--border-subtle); border-radius: 7px; overflow: hidden;
        }
        canvas.desk-canvas { width: 100%; height: 100%; display: block; cursor: crosshair; }
        .chart-crosshair-readout {
            position: absolute; top: 8px; left: 10px;
            background: rgba(4, 8, 18, 0.85); border: 1px solid var(--border-subtle);
            border-radius: 5px; padding: 3px 8px; font-family: var(--font-mono); font-size: 0.62rem;
            color: var(--text-secondary); pointer-events: none;
        }
        .chart-legend {
            display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
            gap: 8px; font-family: var(--font-mono); font-size: 0.63rem; color: var(--text-secondary);
        }
        .legend-items { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
        .legend-dot { width: 7px; height: 7px; border-radius: 2px; display: inline-block; margin-right: 4px; }

        .vol-scanner-layout { display: grid; grid-template-columns: 146px 1fr; gap: 12px; align-items: stretch; min-height: 252px; }
        .radar-column { display: flex; flex-direction: column; align-items: center; justify-content: space-between; gap: 8px; }
        .radar-stage {
            position: relative; width: 142px; height: 142px;
            border-radius: 50%; background: radial-gradient(circle, rgba(34,211,238,0.14) 0%, rgba(168,85,247,0.05) 55%, #03060f 76%);
            border: 1px solid rgba(34, 211, 238, 0.32); overflow: hidden;
        }
        .radar-ring {
            position: absolute; border: 1px dashed rgba(34, 211, 238, 0.14); border-radius: 50%;
            top: 50%; left: 50%; transform: translate(-50%, -50%);
        }
        .radar-ring.r1 { width: 46px; height: 46px; }
        .radar-ring.r2 { width: 94px; height: 94px; }
        .radar-ring.r3 { width: 136px; height: 136px; }
        .radar-cross-h { position: absolute; top: 50%; left: 0; right: 0; height: 1px; background: rgba(34,211,238,0.08); }
        .radar-cross-v { position: absolute; left: 50%; top: 0; bottom: 0; width: 1px; background: rgba(34,211,238,0.08); }
        .radar-sweep {
            position: absolute; inset: 0; border-radius: 50%;
            background: conic-gradient(from 0deg, rgba(34, 211, 238, 0.42) 0deg, rgba(168, 85, 247, 0.12) 55deg, transparent 105deg);
            animation: radarSpin 3.4s linear infinite;
        }
        @keyframes radarSpin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        .radar-blip {
            position: absolute; width: 7px; height: 7px; border-radius: 50%;
            transform: translate(-50%, -50%); animation: blipPulse 2.1s infinite ease-in-out;
        }
        .blip-buy { background: var(--accent-emerald); box-shadow: 0 0 10px var(--accent-emerald); }
        .blip-scan { background: var(--accent-cyan); box-shadow: 0 0 8px var(--accent-cyan); }
        .blip-warn { background: var(--accent-amber); box-shadow: 0 0 8px var(--accent-amber); }
        @keyframes blipPulse {
            0%, 100% { transform: translate(-50%, -50%) scale(1); opacity: 0.95; }
            50% { transform: translate(-50%, -50%) scale(1.45); opacity: 0.5; }
        }
        .radar-meta-box {
            width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle);
            border-radius: 6px; padding: 7px 9px; font-family: var(--font-mono); font-size: 0.6rem;
            color: var(--text-secondary); display: flex; flex-direction: column; gap: 3px;
        }

        .top24-panel-col { display: flex; flex-direction: column; gap: 6px; min-height: 252px; }
        .top24-list-wrap { display: flex; flex-direction: column; gap: 5px; max-height: 222px; overflow-y: auto; padding-right: 2px; }
        .top24-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 6px; flex-wrap: wrap; }
        .top24-row {
            display: grid; grid-template-columns: 92px 68px 1fr 72px; gap: 8px; align-items: center;
            padding: 6px 9px; border-radius: 6px; background: var(--bg-input);
            border: 1px solid var(--border-subtle); font-family: var(--font-mono); font-size: 0.64rem;
            cursor: pointer; transition: all 0.14s ease;
        }
        .top24-row:hover { border-color: var(--accent-cyan); background: var(--bg-elevated); }
        .top24-row.selected-pair { border-color: var(--accent-cyan); background: rgba(34, 211, 238, 0.08); }
        .vol-meter-track { width: 100%; height: 4px; background: rgba(148, 163, 184, 0.15); border-radius: 3px; overflow: hidden; margin-top: 3px; }
        .vol-meter-fill { height: 100%; background: linear-gradient(90deg, #10b981, var(--accent-cyan), var(--accent-violet)); border-radius: 3px; }
        .gainer-subname { font-size: 0.56rem; color: var(--text-muted); display: block; margin-top: 1px; }

        .section-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
        .section-title { font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-secondary); font-family: var(--font-mono); }

        .settings-panel { padding: 14px 16px; display: flex; flex-direction: column; gap: 12px; }
        .ai-readiness-box {
            background: var(--bg-input); border: 1px solid var(--border-subtle);
            border-radius: 7px; padding: 10px 12px; display: flex; flex-direction: column; gap: 7px;
        }
        .ai-readiness-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; font-family: var(--font-mono); font-size: 0.68rem; }
        .progress-track { width: 100%; height: 6px; background: #0f172a; border-radius: 999px; overflow: hidden; }
        .progress-fill { height: 100%; width: 0%; background: linear-gradient(90deg, var(--accent-amber), var(--accent-cyan), var(--accent-emerald)); transition: width 0.35s ease; border-radius: 999px; }

        .quick-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
        .settings-group { background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 7px; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px; }
        .settings-group-title { font-family: var(--font-mono); font-size: 0.66rem; font-weight: 700; color: var(--accent-cyan); text-transform: uppercase; letter-spacing: 0.05em; border-bottom: 1px solid var(--border-subtle); padding-bottom: 6px; }
        .setting-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.72rem; color: var(--text-secondary); }
        .setting-row label { flex: 1; cursor: pointer; }
        .setting-input, .setting-select {
            background: #070d1b; border: 1px solid var(--border-strong); color: var(--text-primary);
            font-family: var(--font-mono); border-radius: 5px; padding: 4px 7px; font-size: 0.68rem; outline: none;
        }
        .setting-input:focus, .setting-select:focus { border-color: var(--accent-cyan); }
        .setting-input { width: 74px; text-align: right; }
        .setting-select { max-width: 155px; }
        .setting-checkbox { width: 15px; height: 15px; accent-color: var(--accent-cyan); cursor: pointer; }

        details.adv-box { background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 7px; padding: 9px 12px; }
        details.adv-box > summary { cursor: pointer; font-family: var(--font-mono); font-size: 0.68rem; font-weight: 700; color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.05em; list-style: none; }
        details.adv-box[open] > summary { color: var(--accent-cyan); margin-bottom: 10px; }
        .adv-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }

        .settings-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; border-top: 1px solid var(--border-subtle); padding-top: 11px; }
        .save-status { font-family: var(--font-mono); font-size: 0.68rem; color: var(--accent-emerald); font-weight: 600; }

        .table-card { overflow: hidden; }
        .table-scroll { max-height: 240px; overflow-y: auto; }
        table { width: 100%; border-collapse: collapse; text-align: left; font-family: var(--font-mono); font-size: 0.7rem; }
        th {
            color: var(--text-muted); font-weight: 600; padding: 9px 11px;
            border-bottom: 1px solid var(--border-subtle); font-size: 0.62rem;
            text-transform: uppercase; letter-spacing: 0.05em;
            background: rgba(10, 17, 34, 0.96); position: sticky; top: 0; z-index: 2;
        }
        td { padding: 9px 11px; border-bottom: 1px solid rgba(56, 189, 248, 0.08); color: var(--text-primary); }
        tr:hover td { background: rgba(34, 211, 238, 0.03); }
        tr:last-child td { border-bottom: none; }

        .filter-bar { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
        .filter-input {
            background: var(--bg-input); border: 1px solid var(--border-strong); color: var(--text-primary);
            font-family: var(--font-mono); border-radius: 5px; padding: 4px 9px; font-size: 0.68rem; outline: none; width: 130px;
        }
        .filter-input:focus { border-color: var(--accent-cyan); }
        .logs-box {
            padding: 11px 14px; height: 210px; max-height: 210px; overflow-y: auto;
            font-family: var(--font-mono); font-size: 0.69rem; color: var(--text-secondary);
            display: flex; flex-direction: column; gap: 5px;
        }
        .log-line { white-space: pre-wrap; word-break: break-all; line-height: 1.45; border-bottom: 1px dashed rgba(56, 189, 248, 0.08); padding-bottom: 4px; }
        .log-line:last-child { border-bottom: none; }

        .text-green { color: var(--accent-emerald); font-weight: 700; }
        .text-red { color: var(--accent-crimson); font-weight: 700; }
        .text-yellow { color: var(--accent-amber); font-weight: 700; }
        .text-cyan { color: var(--accent-cyan); font-weight: 700; }

        .modal-backdrop {
            position: fixed; inset: 0; background: rgba(2, 5, 13, 0.78);
            backdrop-filter: blur(5px); display: none; align-items: center; justify-content: center; z-index: 999; padding: 16px;
        }
        .modal-backdrop.open { display: flex; }
        .modal-card {
            background: #080f20; border: 1px solid var(--border-strong); border-radius: 9px;
            max-width: 420px; width: 100%; padding: 18px; display: flex; flex-direction: column; gap: 14px;
            box-shadow: 0 22px 55px rgba(0, 0, 0, 0.85);
        }
        .modal-title { font-family: var(--font-mono); font-size: 0.82rem; font-weight: 700; color: var(--accent-cyan); }
        .modal-msg { font-size: 0.78rem; color: var(--text-secondary); line-height: 1.5; }
        .modal-actions { display: flex; justify-content: flex-end; gap: 8px; }

        .toast-container { position: fixed; right: 18px; bottom: 18px; display: flex; flex-direction: column; gap: 8px; z-index: 1000; }
        .toast {
            background: #091226; border: 1px solid var(--border-strong); color: var(--text-primary);
            font-family: var(--font-mono); font-size: 0.68rem; padding: 9px 13px; border-radius: 6px;
            box-shadow: 0 10px 25px rgba(0, 0, 0, 0.65); max-width: 340px;
        }
        .toast.toast-ok { border-color: rgba(16, 185, 129, 0.6); color: var(--accent-emerald); }
        .toast.toast-err { border-color: rgba(244, 63, 94, 0.6); color: var(--accent-crimson); }

        @media (max-width: 1180px) {
            .quick-grid { grid-template-columns: repeat(2, 1fr); }
            .visual-desk-grid { grid-template-columns: 1fr; }
        }
        @media (max-width: 1000px) { .stats-grid { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 720px) {
            .quick-grid, .adv-grid, .stats-grid, .vol-scanner-layout { grid-template-columns: 1fr; }
            .top24-row { grid-template-columns: 82px 62px 1fr 64px; }
            body { padding: 10px; }
        }
    </style>
</head>
<body>
    <div class="container">
        <header class="quantum-panel desk-header">
            <div class="header-top">
                <div class="brand">
                    <div class="brand-title-row">
                        <span class="quantum-badge"><span class="quantum-badge-dot"></span>QUANTUM NEURAL GRID</span>
                        <h1>APEX MATRIX_SCALPER_v1_BOT + AI</h1>
                    </div>
                    <div class="telemetry-strip">
                        <span class="telemetry-item" id="header-pair">Demo exekucia (Live OKX data)</span>
                        <span class="telemetry-item">Zostatok: <span id="header-balance" class="telemetry-val">-- USDC</span></span>
                        <span class="telemetry-item">Aktivny TF: <span id="header-tf" class="telemetry-val">{{ CURRENT_TIMEFRAME }}</span></span>
                        <span class="telemetry-item">Fib: <span id="header-fib" class="telemetry-val">{{ SETTINGS.fib_choice }}</span></span>
                        <span class="telemetry-item">Fixny SL: <span id="header-sl" class="telemetry-val">{% if SETTINGS.use_fixed_sl %}-{{ SETTINGS.fixed_sl_pct }}%{% else %}OFF{% endif %}</span></span>
                        <span class="telemetry-item">AI Model: <span id="header-ai" class="telemetry-val-cyan">Nacitavam...</span></span>
                        <span class="telemetry-item">AI Pamat (ulozene): <span id="header-ai-learned" class="telemetry-val">0 obchodov (0W / 0L)</span></span>
                        <span class="telemetry-item">Shadow Pine WR: <span id="header-shadow-wr" class="telemetry-val-cyan">0.0% (0W / 0L)</span></span>
                    </div>
                </div>

                <div class="header-actions">
                    <div class="custom-buy-box">
                        <input type="text" id="custom-coin" class="custom-buy-input" placeholder="NES">
                        <button class="btn btn-on btn-mini" onclick="manualBuyCustom()">BUY</button>
                    </div>
                    <button id="compounding-btn" class="btn {% if SETTINGS.compounding_enabled %}btn-active-pill{% endif %}" onclick="toggleCompounding()">
                        COMPOUND: {% if SETTINGS.compounding_enabled %}ON{% else %}OFF{% endif %}
                    </button>
                    <button id="btc-btn" class="btn {% if SETTINGS.use_btc_filter %}btn-on{% else %}btn-off{% endif %}" onclick="toggleBtcFilter()">
                        BTC: {% if SETTINGS.use_btc_filter %}ON{% else %}OFF{% endif %}
                    </button>
                    <button id="bot-btn" class="btn {% if IS_BOT_ACTIVE %}btn-on{% else %}btn-off{% endif %}" onclick="toggleBot()">
                        {% if IS_BOT_ACTIVE %}ACTIVE{% else %}PAUSED{% endif %}
                    </button>
                    <button id="sell-btn" class="btn btn-sell" onclick="sellNow()" disabled>SELL ALL</button>
                </div>
            </div>

            <div class="control-ribbon">
                <div class="ribbon-group">
                    <span class="ribbon-label">Timeframe</span>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '5M' %}btn-active-pill{% endif %}" data-tf="5m" onclick="setTf('5m')">5M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '8M' %}btn-active-pill{% endif %}" data-tf="8m" onclick="setTf('8m')">8M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '10M' %}btn-active-pill{% endif %}" data-tf="10m" onclick="setTf('10m')">10M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '15M' %}btn-active-pill{% endif %}" data-tf="15m" onclick="setTf('15m')">15M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '20M' %}btn-active-pill{% endif %}" data-tf="20m" onclick="setTf('20m')">20M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '30M' %}btn-active-pill{% endif %}" data-tf="30m" onclick="setTf('30m')">30M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '45M' %}btn-active-pill{% endif %}" data-tf="45m" onclick="setTf('45m')">45M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '2H' %}btn-active-pill{% endif %}" data-tf="2h" onclick="setTf('2h')">2H</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '4H' %}btn-active-pill{% endif %}" data-tf="4h" onclick="setTf('4h')">4H</button>
                </div>

                <div class="ribbon-group">
                    <span class="ribbon-label">Paralelne</span>
                    <button class="parallel-btn btn btn-mini {% if SETTINGS.max_parallel == 1 %}btn-active-pill{% endif %}" data-val="1" onclick="setParallel(1)">1x</button>
                    <button class="parallel-btn btn btn-mini {% if SETTINGS.max_parallel == 2 %}btn-active-pill{% endif %}" data-val="2" onclick="setParallel(2)">2x</button>
                    <button class="parallel-btn btn btn-mini {% if SETTINGS.max_parallel == 3 %}btn-active-pill{% endif %}" data-val="3" onclick="setParallel(3)">3x</button>
                    <button class="parallel-btn btn btn-mini {% if SETTINGS.max_parallel == 4 %}btn-active-pill{% endif %}" data-val="4" onclick="setParallel(4)">4x</button>
                </div>

                <div class="ribbon-group">
                    <span class="ribbon-label">Rozpocet</span>
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 500 %}btn-active-pill{% endif %}" data-val="500" onclick="setBudget(500)">500</button>
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 1000 %}btn-active-pill{% endif %}" data-val="1000" onclick="setBudget(1000)">1K</button>
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 2000 %}btn-active-pill{% endif %}" data-val="2000" onclick="setBudget(2000)">2K</button>
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 3000 %}btn-active-pill{% endif %}" data-val="3000" onclick="setBudget(3000)">3K</button>
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 5000 %}btn-active-pill{% endif %}" data-val="5000" onclick="setBudget(5000)">5K</button>
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 10000 %}btn-active-pill{% endif %}" data-val="10000" onclick="setBudget(10000)">10K</button>
                </div>
            </div>
        </header>

        <div class="quantum-panel status-bar">
            <div class="status-left">
                <div class="pulse-dot"></div>
                <span id="current-stage">{{ CURRENT_STAGE }}</span>
            </div>
            <div class="status-right">
                <span id="last-update-tag" class="update-tag">Aktualizacia: --:--:--</span>
                <span id="market-regime-badge" class="regime-badge regime-bull">BYCI TRH</span>
            </div>
        </div>

        <section class="stats-grid">
            <div class="quantum-panel stat-card">
                <div class="stat-label">Win Rate</div>
                <div class="stat-value" id="stat-winrate">0.0%</div>
                <div class="stat-sub">Uspesnost uzavretych obchodov</div>
            </div>
            <div class="quantum-panel stat-card">
                <div class="stat-label">Total Trades</div>
                <div class="stat-value" id="stat-trades">0</div>
                <div class="stat-sub">Dokoncene pozicie v historii</div>
            </div>
            <div class="quantum-panel stat-card">
                <div class="stat-label">Win / Loss</div>
                <div class="stat-value" id="stat-winloss">0W / 0L</div>
                <div class="stat-sub">Ziskove vs. stratove obchody</div>
            </div>
            <div class="quantum-panel stat-card">
                <div class="stat-label">Net PnL (po poplatkoch)</div>
                <div class="stat-value" id="stat-pnl">+0.00 $</div>
                <div class="stat-sub" id="stat-pnl-sub">Hruby: +0.00 $ | Poplatky: -0.00 $</div>
            </div>
        </section>

        <section class="visual-desk-grid">
            <div class="quantum-panel visual-card" id="center-ai-learning-card">
                <div class="visual-header">
                    <div class="visual-title">
                        <span>Autonómne AI Učenie &amp; Imaginárny Pine Simulátor</span>
                        <span class="live-pill">SHADOW LIVE</span>
                        <span class="violet-pill" id="ai-card-tf-pill">{{ CURRENT_TIMEFRAME }}</span>
                    </div>
                    <div class="ribbon-group">
                        <button class="btn btn-mini btn-on" onclick="manualTrainAi()">DOTRENOVAŤ AI</button>
                    </div>
                </div>

                <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:2px;">
                    <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:9px 10px;">
                        <div class="stat-label" style="font-size:0.58rem;">Imaginárne obchody</div>
                        <div class="stat-value" style="font-size:1.05rem;margin-top:3px;" id="ai-card-shadow-total">0</div>
                        <div class="stat-sub" style="font-size:0.58rem;" id="ai-card-shadow-open">Otvorené: 0</div>
                    </div>
                    <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:9px 10px;">
                        <div class="stat-label" style="font-size:0.58rem;">Shadow W / L &amp; Win Rate</div>
                        <div class="stat-value text-cyan" style="font-size:1.05rem;margin-top:3px;" id="ai-card-shadow-wr">0.0%</div>
                        <div class="stat-sub" style="font-size:0.58rem;" id="ai-card-shadow-wl">0W / 0L</div>
                    </div>
                    <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:9px 10px;">
                        <div class="stat-label" style="font-size:0.58rem;">Priemerný Shadow výsledok</div>
                        <div class="stat-value" style="font-size:1.05rem;margin-top:3px;" id="ai-card-shadow-avg">+0.00%</div>
                        <div class="stat-sub" style="font-size:0.58rem;" id="ai-card-shadow-pnl">Spolu: +0.00 $</div>
                    </div>
                </div>

                <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:10px 12px;display:flex;flex-direction:column;gap:7px;">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-family:var(--font-mono);font-size:0.66rem;">
                        <span>Aktuálna AI pravdepodobnosť: <b class="text-cyan" id="ai-card-prob">--</b></span>
                        <span>Režim poradcu: <b class="text-yellow" id="ai-card-mode">ZBIERA VZORY</b></span>
                        <span>AI Pamäť (ul./tr.): <b id="ai-card-memory">0 / 0 vz.</b></span>
                    </div>
                    <div style="font-family:var(--font-mono);font-size:0.64rem;color:var(--text-secondary);">
                        Hlavné faktory signálu: <b class="text-cyan" id="ai-card-factors">--</b>
                    </div>
                    <div class="progress-track">
                        <div id="ai-card-readiness-bar" class="progress-fill"></div>
                    </div>
                    <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:0.6rem;color:var(--text-muted);">
                        <span id="ai-card-readiness-txt">Pripustnosť AI: 0.0% / cieľ 80.0%</span>
                        <span id="ai-card-last-trade">Posledný shadow: --</span>
                    </div>
                </div>

                <div class="chart-legend" style="margin-top:auto;">
                    <div class="legend-items">
                        <span><i class="legend-dot" style="background:#22d3ee;"></i>DOKAZAL_SOM_TO_SYNC</span>
                        <span><i class="legend-dot" style="background:#10b981;"></i>Bez brzdiacich filtrov</span>
                    </div>
                    <span id="ai-card-file-lbl" class="text-cyan">shadow_pine_trades.json</span>
                </div>
            </div>

            <div class="quantum-panel visual-card">
                <div class="visual-header">
                    <div class="visual-title">
                        <span>OKX Top 24h Volume Scanner · Spot Top Gainers (USDC)</span>
                        <span class="live-pill" id="top24-source-pill">OKX 24H LIVE</span>
                    </div>
                    <span id="top24-updated-tag" class="update-tag">24h USDC Gainers</span>
                </div>

                <div class="vol-scanner-layout">
                    <div class="radar-column">
                        <div class="radar-stage" id="radar-stage">
                            <div class="radar-ring r1"></div>
                            <div class="radar-ring r2"></div>
                            <div class="radar-ring r3"></div>
                            <div class="radar-cross-h"></div>
                            <div class="radar-cross-v"></div>
                            <div class="radar-sweep"></div>
                            <div class="radar-blip blip-buy" style="top: 24%; left: 68%;" title="Top Gainer #1"></div>
                            <div class="radar-blip blip-buy" style="top: 58%; left: 32%;" title="Top Gainer #2"></div>
                            <div class="radar-blip blip-scan" style="top: 38%; left: 26%;" title="USDC Spot Scan"></div>
                            <div class="radar-blip blip-warn" style="top: 72%; left: 70%;" title="24h Range Pulse"></div>
                        </div>
                        <div class="radar-meta-box">
                            <span>Aktivny par: <b class="text-cyan" id="radar-active-pair">NES/USDC</b></span>
                            <span>24h Rast: <b class="text-green" id="radar-active-chg">+19.24%</b></span>
                            <span>24h Objem: <b class="text-yellow" id="radar-active-vol">$84.73M</b></span>
                        </div>
                    </div>

                    <div class="top24-panel-col">
                        <div id="top5m-pick-banner" style="padding:7px 9px;border-radius:6px;background:rgba(34,211,238,0.08);border:1px solid rgba(34,211,238,0.35);font-family:var(--font-mono);font-size:0.63rem;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                            <div>
                                <b class="text-cyan" id="top5m-pick-headline">5M PORADCA: Vyhodnocujem USDC Top Gainerov...</b>
                                <div style="color:var(--text-secondary);font-size:0.59rem;margin-top:2px;" id="top5m-pick-reason">Porovnavam 5m objem, EMA9 a prehriatie po 24h raste.</div>
                            </div>
                            <button class="btn btn-mini btn-on" id="top5m-focus-btn" style="display:none;" onclick="focusTop5mPick()">VYBRAT TOP 1</button>
                        </div>
                        <div class="top24-toolbar">
                            <span class="update-tag" id="top24-count-lbl">Spot Top Gainers · USDC par (zoradene podla 24h %)</span>
                            <button class="btn btn-mini" onclick="refreshOkxTop24Volume(true)">OBNOVIT 24H</button>
                        </div>
                        <div class="top24-list-wrap" id="top24-volume-list">
                            <div class="top24-row">
                                <b>NES/USDC</b>
                                <span class="text-green">+19.24%</span>
                                <span>Nacitavam OKX 24h USDC gainers...</span>
                                <span class="text-green">TOP #1</span>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Nastavenia bota (vsetky pravidla si riadite tu v APEX rozhrani)</span>
                <span id="pine-active-badge" class="text-yellow mono" style="font-size: 0.68rem;">REZIM: {{ SETTINGS.mode_choice }} · FIB {{ SETTINGS.fib_choice }}</span>
            </div>
            <div class="quantum-panel settings-panel">
                <div class="ai-readiness-box">
                    <div class="ai-readiness-top">
                        <span id="ai-learned-summary" class="text-yellow">AI naucenie: 0.0% / ciel 80% (chyba ~160 obchodov) | Ulozene obchody: 0 (0W / 0L) | Pravdepodobnost: --</span>
                        <button class="btn btn-mini btn-on" onclick="manualTrainAi()">DOTRENOVAT AI TERAZ</button>
                    </div>
                    <div class="progress-track">
                        <div id="ai-readiness-bar" class="progress-fill"></div>
                    </div>
                    <div class="ai-readiness-top" style="font-size: 0.64rem; color: var(--text-secondary);">
                        <span id="shadow-sim-summary">Shadow Pine simulator: nacitavam...</span>
                    </div>
                </div>

                <div class="quick-grid">
                    <div class="settings-group">
                        <div class="settings-group-title">1. Vstup, FIB a volitelne filtre</div>
                        <div class="setting-row">
                            <label for="pine-mode">Rezim strategie</label>
                            <select id="pine-mode" class="setting-select">
                                <option value="FIB" {% if SETTINGS.mode_choice == 'FIB' %}selected{% endif %}>Fibonacci Touch (FIB)</option>
                                <option value="ALL_GREEN" {% if SETTINGS.mode_choice == 'ALL_GREEN' %}selected{% endif %}>All Green</option>
                                <option value="BREAKOUT" {% if SETTINGS.mode_choice == 'BREAKOUT' %}selected{% endif %}>Breakout</option>
                            </select>
                        </div>
                        <div class="setting-row">
                            <label for="pine-fib-choice">Nakupna Fib hladina</label>
                            <select id="pine-fib-choice" class="setting-select">
                                <option value="0.50" {% if SETTINGS.fib_choice == '0.50' %}selected{% endif %}>0.50</option>
                                <option value="0.618" {% if SETTINGS.fib_choice == '0.618' %}selected{% endif %}>0.618</option>
                                <option value="0.786" {% if SETTINGS.fib_choice == '0.786' %}selected{% endif %}>0.786</option>
                            </select>
                        </div>
                        <div class="setting-row">
                            <label for="pine-green-ha">Vyzadovat zelenu HA sviecku</label>
                            <input type="checkbox" id="pine-green-ha" class="setting-checkbox" {% if SETTINGS.require_green_ha_buy %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-require-bull">Len BYCI trh (BULL) na TF</label>
                            <input type="checkbox" id="pine-require-bull" class="setting-checkbox" {% if SETTINGS.require_bull_tf_buy %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-sell-before-rebuy">Dalsi BUY az po signale SELL</label>
                            <input type="checkbox" id="pine-sell-before-rebuy" class="setting-checkbox" {% if SETTINGS.require_sell_before_rebuy %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-use-ai">Autonomny AI filter</label>
                            <input type="checkbox" id="pine-use-ai" class="setting-checkbox" {% if SETTINGS.use_ai_filter %}checked{% endif %}>
                        </div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">2. Ciel (TP) a Stop-Loss (SL)</div>
                        <div class="setting-row">
                            <label for="pine-use-fixed-sl">Fixny SL zapnuty</label>
                            <input type="checkbox" id="pine-use-fixed-sl" class="setting-checkbox" {% if SETTINGS.use_fixed_sl %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-fixed-sl-pct">Fixny SL (%)</label>
                            <input type="number" id="pine-fixed-sl-pct" class="setting-input" min="0.1" max="50.0" step="0.1" value="{{ SETTINGS.fixed_sl_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="pine-use-fixed-tp">Fixny TP zapnuty</label>
                            <input type="checkbox" id="pine-use-fixed-tp" class="setting-checkbox" {% if SETTINGS.use_fixed_tp %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-fixed-tp-pct">Fixny TP (%)</label>
                            <input type="number" id="pine-fixed-tp-pct" class="setting-input" min="0.1" max="100.0" step="0.1" value="{{ SETTINGS.fixed_tp_pct }}">
                        </div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">3. Rychly vystup & Simulacia poplatkov</div>
                        <div class="setting-row">
                            <label for="pine-use-ha-exit">Exit pri otoceni HA</label>
                            <input type="checkbox" id="pine-use-ha-exit" class="setting-checkbox" {% if SETTINGS.use_ha_exit %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-ha-consec">Cervene HA sviecky</label>
                            <select id="pine-ha-consec" class="setting-select">
                                <option value="1" {% if SETTINGS.ha_exit_consecutive == 1 %}selected{% endif %}>1</option>
                                <option value="2" {% if SETTINGS.ha_exit_consecutive == 2 %}selected{% endif %}>2</option>
                                <option value="3" {% if SETTINGS.ha_exit_consecutive == 3 %}selected{% endif %}>3</option>
                            </select>
                        </div>
                        <div class="setting-row">
                            <label for="pine-use-osc-sell">SELL pri obrate oscilatora</label>
                            <input type="checkbox" id="pine-use-osc-sell" class="setting-checkbox" {% if SETTINGS.sell_on_osc_reversal %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-sim-fees">Simulovat OKX poplatky (BUY+SELL)</label>
                            <input type="checkbox" id="pine-sim-fees" class="setting-checkbox" {% if SETTINGS.simulate_fees %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-taker-fee">Poplatok za 1 stranu (%)</label>
                            <input type="number" id="pine-taker-fee" class="setting-input" min="0.00" max="2.00" step="0.01" value="{{ SETTINGS.taker_fee_pct }}">
                        </div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">4. Ochrana TS / BE / TTP & Shadow</div>
                        <div class="setting-row">
                            <label for="pine-use-trailing">Trailing Stop zapnuty</label>
                            <input type="checkbox" id="pine-use-trailing" class="setting-checkbox" {% if SETTINGS.use_trailing %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-trail-pct">Vzdialenost TS (%)</label>
                            <input type="number" id="pine-trail-pct" class="setting-input" min="0.1" max="50.0" step="0.1" value="{{ SETTINGS.trail_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="pine-use-be">Break-Even zapnuty</label>
                            <input type="checkbox" id="pine-use-be" class="setting-checkbox" {% if SETTINGS.use_breakeven %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-be-trigger">Zisk % pre Break-Even</label>
                            <input type="number" id="pine-be-trigger" class="setting-input" min="0.05" max="50.0" step="0.05" value="{{ SETTINGS.be_trigger_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="pine-use-ttp">Trailing TP zapnuty</label>
                            <input type="checkbox" id="pine-use-ttp" class="setting-checkbox" {% if SETTINGS.use_trailing_tp %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-ttp-trigger">Aktivacia TTP (%)</label>
                            <input type="number" id="pine-ttp-trigger" class="setting-input" min="0.1" max="100.0" step="0.1" value="{{ SETTINGS.ttp_trigger_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="pine-ttp-callback">Odstup TTP (%)</label>
                            <input type="number" id="pine-ttp-callback" class="setting-input" min="0.05" max="50.0" step="0.05" value="{{ SETTINGS.ttp_callback_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="pine-shadow-enabled">Imaginárny Pine simulátor</label>
                            <input type="checkbox" id="pine-shadow-enabled" class="setting-checkbox" {% if SETTINGS.shadow_sim_enabled %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-shadow-filters">Použiť filtre na Shadow obchody</label>
                            <input type="checkbox" id="pine-shadow-filters" class="setting-checkbox" {% if SETTINGS.shadow_pine_use_filters %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="pine-shadow-learn">Učiť AI zo Shadow obchodov</label>
                            <input type="checkbox" id="pine-shadow-learn" class="setting-checkbox" {% if SETTINGS.shadow_learn_ai %}checked{% endif %}>
                        </div>
                    </div>
                </div>

                <details class="adv-box">
                    <summary>Pokrocile parametre indikatorov a ochrany proti nahlemu rastu (volitelne)</summary>
                    <div class="adv-grid">
                        <div class="settings-group">
                            <div class="settings-group-title">Indikatory & Prisne filtre</div>
                            <div class="setting-row"><label for="pine-fast-len">Rychla dlzka (Fast MA)</label><input type="number" id="pine-fast-len" class="setting-input" min="1" max="200" value="{{ SETTINGS.fast_len }}"></div>
                            <div class="setting-row"><label for="pine-slow-len">Pomala dlzka (Slow MA)</label><input type="number" id="pine-slow-len" class="setting-input" min="1" max="300" value="{{ SETTINGS.slow_len }}"></div>
                            <div class="setting-row"><label for="pine-signal-len">Signalna dlzka</label><input type="number" id="pine-signal-len" class="setting-input" min="1" max="200" value="{{ SETTINGS.signal_len }}"></div>
                            <div class="setting-row"><label for="pine-pred-look">Predikcia (Lookback)</label><input type="number" id="pine-pred-look" class="setting-input" min="1" max="10" value="{{ SETTINGS.pred_look }}"></div>
                            <div class="setting-row"><label for="pine-pivot-len">Dlzka pivotu (Pivot Len)</label><input type="number" id="pine-pivot-len" class="setting-input" min="1" max="10" value="{{ SETTINGS.pivot_len }}"></div>
                            <div class="setting-row"><label for="pine-strict-filter">Prisny nakupny filter</label><input type="checkbox" id="pine-strict-filter" class="setting-checkbox" {% if SETTINGS.strict_buy_filter %}checked{% endif %}></div>
                        </div>
                        <div class="settings-group">
                            <div class="settings-group-title">Ochrana proti nahlemu rastu & AI prah</div>
                            <div class="setting-row"><label for="pine-block-sideways">Blokovat bocny trh</label><input type="checkbox" id="pine-block-sideways" class="setting-checkbox" {% if SETTINGS.block_sideways_buy %}checked{% endif %}></div>
                            <div class="setting-row"><label for="pine-min-rel-vol">Min. relativny objem</label><input type="number" id="pine-min-rel-vol" class="setting-input" min="0" max="5" step="0.1" value="{{ SETTINGS.min_rel_volume }}"></div>
                            <div class="setting-row"><label for="pine-anti-chase">Ochrana proti nahlemu rastu</label><input type="checkbox" id="pine-anti-chase" class="setting-checkbox" {% if SETTINGS.use_anti_chase %}checked{% endif %}></div>
                            <div class="setting-row"><label for="pine-max-pump">Max. rast sviecky (%)</label><input type="number" id="pine-max-pump" class="setting-input" min="0.1" max="5" step="0.05" value="{{ SETTINGS.max_candle_pump_pct }}"></div>
                            <div class="setting-row"><label for="pine-max-ema-dist">Max. odstup nad EMA9 (%)</label><input type="number" id="pine-max-ema-dist" class="setting-input" min="0.1" max="5" step="0.05" value="{{ SETTINGS.max_ema9_dist_pct }}"></div>
                            <div class="setting-row"><label for="pine-max-wick">Max. horny knot (0.1-0.95)</label><input type="number" id="pine-max-wick" class="setting-input" min="0.1" max="0.95" step="0.05" value="{{ SETTINGS.max_upper_wick_ratio }}"></div>
                            <div class="setting-row"><label for="pine-max-slip">Max. sklz ceny (%)</label><input type="number" id="pine-max-slip" class="setting-input" min="0.05" max="5" step="0.05" value="{{ SETTINGS.max_entry_slip_pct }}"></div>
                            <div class="setting-row"><label for="pine-ai-min-prob">Min. AI pravdepodobnost</label><input type="number" id="pine-ai-min-prob" class="setting-input" min="0.25" max="0.9" step="0.01" value="{{ SETTINGS.ai_min_prob }}"></div>
                        </div>
                    </div>
                </details>

                <div class="settings-footer">
                    <span id="pine-save-status" class="save-status">Pripravene.</span>
                    <div class="ribbon-group">
                        <button class="btn btn-mini" style="border-color:rgba(244,63,94,0.55);color:#fda4af;" onclick="cleanResetLearning()">CISTY RESET UCENIA</button>
                        <button class="btn btn-on" onclick="savePineSettings()">ULOZIT NASTAVENIA</button>
                    </div>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Imaginárne („Shadow“) Pine obchody (logika Pine skriptu + nastaviteľné filtre)</span>
                <span id="shadow-badge-detail" class="text-cyan mono" style="font-size: 0.68rem;">WR: 0.0% · 0W / 0L · Otvorene: 0</span>
            </div>
            <div class="quantum-panel table-card">
                <div class="table-scroll">
                    <table>
                        <thead>
                            <tr>
                                <th>Cas</th>
                                <th>Par / TF</th>
                                <th>Rezim</th>
                                <th>Vstup -> Vystup</th>
                                <th>Dovoz vystupu</th>
                                <th>Cisty PnL</th>
                            </tr>
                        </thead>
                        <tbody id="shadow-trades-body">
                            <tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete imaginarne Pine obchody.</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Aktivne pozicie</span>
                <span id="active-positions-count" class="text-cyan mono" style="font-size: 0.68rem;">0 / {{ SETTINGS.max_parallel }}</span>
            </div>
            <div class="quantum-panel table-card">
                <div class="table-scroll">
                    <table>
                        <thead>
                            <tr>
                                <th>Par</th>
                                <th>Vstup</th>
                                <th>Aktualna</th>
                                <th>Mnozstvo</th>
                                <th>Investicia</th>
                                <th>Poplatky</th>
                                <th>Cisty PnL</th>
                                <th>Hruby PnL</th>
                                <th>Ochrana (SL / TTP / TS / BE)</th>
                                <th>Akcia</th>
                            </tr>
                        </thead>
                        <tbody id="active-trades-body">
                            <tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne otvorene pozicie.</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Trhovy skener (zive data)</span>
                <div class="filter-bar">
                    <input type="text" id="scanner-search" class="filter-input" placeholder="Hladat par..." oninput="renderScannerTable()">
                    <button class="btn btn-mini btn-active-pill" id="filter-all" onclick="setScannerFilter('ALL')">Vsetky</button>
                    <button class="btn btn-mini" id="filter-buy" onclick="setScannerFilter('BUY')">BUY</button>
                    <button class="btn btn-mini" id="filter-pos" onclick="setScannerFilter('POS')">V pozicii</button>
                </div>
            </div>
            <div class="quantum-panel table-card">
                <div class="table-scroll">
                    <table>
                        <thead>
                            <tr>
                                <th>Par</th>
                                <th>Cena</th>
                                <th>Oscilator</th>
                                <th>Impulz</th>
                                <th>AI Skore</th>
                                <th>Pozicia</th>
                                <th>Break-Even</th>
                                <th>Trailing TP</th>
                                <th>Stop (SL / TS)</th>
                                <th>Signal</th>
                            </tr>
                        </thead>
                        <tbody id="scanner-body">
                            <tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:18px;">Nacitavam trhove data...</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Historia obchodov</span>
                <span class="text-muted mono" style="font-size: 0.66rem;">Posledne dokoncene obchody</span>
            </div>
            <div class="quantum-panel table-card">
                <div class="table-scroll">
                    <table>
                        <thead>
                            <tr>
                                <th>Cas</th>
                                <th>Par</th>
                                <th>Dovoz</th>
                                <th>Cisty PnL</th>
                                <th>Hruby PnL</th>
                                <th>Poplatky</th>
                            </tr>
                        </thead>
                        <tbody id="history-body">
                            <tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne uzavrete obchody.</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Systemove logy</span>
                <div class="filter-bar">
                    <span id="log-retention-info" class="update-tag">Retencia: 2h (24h archiv) · Cistenie: --</span>
                    <button class="btn btn-mini btn-active-pill" id="log-filter-ALL" onclick="setLogFilter('ALL')">Vsetky</button>
                    <button class="btn btn-mini" id="log-filter-TRADE" onclick="setLogFilter('TRADE')">Obchody</button>
                    <button class="btn btn-mini" id="log-filter-FILTER" onclick="setLogFilter('FILTER')">Filtre</button>
                    <button class="btn btn-mini" id="log-filter-ERROR" onclick="setLogFilter('ERROR')">Chyby</button>
                    <button class="btn btn-mini" style="border-color:rgba(244,63,94,0.45);color:#fda4af;" onclick="clearSystemLogs()">VYCISTIT LOGY</button>
                </div>
            </div>
            <div class="quantum-panel logs-box" id="logs-container">
                <div class="log-line">Cakam na systemove udalosti...</div>
            </div>
        </section>
    </div>

    <div class="modal-backdrop" id="confirm-modal">
        <div class="modal-card">
            <div class="modal-title" id="modal-title">Potvrdenie akcie</div>
            <div class="modal-msg" id="modal-msg">Naozaj chcete vykonat tuto akciu?</div>
            <div class="modal-actions">
                <button class="btn btn-mini" onclick="closeConfirmModal(false)">Zrusit</button>
                <button class="btn btn-mini btn-sell" id="modal-ok-btn" onclick="closeConfirmModal(true)">Potvrdit</button>
            </div>
        </div>
    </div>

    <div class="toast-container" id="toast-container"></div>

    <script id="apex-initial-data" type="application/json">
        {
            "isBotActive": {{ "true" if IS_BOT_ACTIVE else "false" }},
            "currentTf": {{ CURRENT_TIMEFRAME|tojson }},
            "maxParallel": {{ SETTINGS.max_parallel|int }},
            "maxBudgetCap": {{ SETTINGS.max_budget_cap|int }},
            "compoundingEnabled": {{ "true" if SETTINGS.compounding_enabled else "false" }},
            "useBtcFilter": {{ "true" if SETTINGS.use_btc_filter else "false" }},
            "fibChoice": {{ SETTINGS.fib_choice|tojson }},
            "initialSymbols": {{ TOP_LIQUID_SYMBOLS|tojson }}
        }
    </script>

    <script>
        const INITIAL_DATA = JSON.parse(document.getElementById("apex-initial-data").textContent || "{}");
        let isBotActive = Boolean(INITIAL_DATA.isBotActive);
        let currentTf = INITIAL_DATA.currentTf || "15M";
        let maxParallel = Number(INITIAL_DATA.maxParallel || 1);
        let maxBudgetCap = Number(INITIAL_DATA.maxBudgetCap || 1000);
        let compoundingEnabled = Boolean(INITIAL_DATA.compoundingEnabled);
        let useBtcFilter = Boolean(INITIAL_DATA.useBtcFilter);
        let currentFibChoice = INITIAL_DATA.fibChoice || "0.786";
        let availableSymbols = Array.isArray(INITIAL_DATA.initialSymbols) && INITIAL_DATA.initialSymbols.length ? INITIAL_DATA.initialSymbols : ["SOL-USDC", "SUI-USDC", "DOGE-USDC"];

        let latestScannerData = {};
        let latestActiveTrades = {};
        let scannerFilter = "ALL";
        let logFilter = "ALL";
        let latestLogEntries = [];
        let selectedChartCoin = (availableSymbols[0] || "SOL-USDC").split("-")[0];
        let latestChartCandles = [];
        let hoverCandleIdx = null;
        let top24GainersCache = [];
        let top5mPickSymbol = null;
        let confirmResolver = null;

        const OKX_BASE_URLS = ["https://www.okx.com", "https://aws.okx.com"];
        const EXCLUDED_SPOT_COINS = new Set(["BTC", "ETH", "USDT", "USDC", "DAI", "FDUSD", "EUR", "GBP"]);

        function showToast(msg, type = "info") {
            const box = document.getElementById("toast-container");
            if (!box) return;
            const el = document.createElement("div");
            el.className = "toast" + (type === "ok" ? " toast-ok" : type === "err" ? " toast-err" : "");
            el.textContent = msg;
            box.appendChild(el);
            setTimeout(() => { el.remove(); }, 3400);
        }

        function askConfirmation(title, message) {
            return new Promise((resolve) => {
                confirmResolver = resolve;
                document.getElementById("modal-title").textContent = title;
                document.getElementById("modal-msg").textContent = message;
                document.getElementById("confirm-modal").classList.add("open");
            });
        }

        function closeConfirmModal(accepted) {
            document.getElementById("confirm-modal").classList.remove("open");
            if (confirmResolver) {
                const fn = confirmResolver;
                confirmResolver = null;
                fn(Boolean(accepted));
            }
        }

        function formatPriceSmart(p) {
            const num = Number(p || 0);
            if (!isFinite(num) || num <= 0) return "--";
            if (num >= 100) return num.toFixed(2);
            if (num >= 1) return num.toFixed(4);
            if (num >= 0.01) return num.toFixed(5);
            return num.toFixed(6);
        }

        function formatCompactUsd(val) {
            const n = Number(val || 0);
            if (!isFinite(n) || n <= 0) return "$0";
            if (n >= 1e9) return "$" + (n / 1e9).toFixed(2) + "B";
            if (n >= 1e6) return "$" + (n / 1e6).toFixed(2) + "M";
            if (n >= 1e3) return "$" + (n / 1e3).toFixed(1) + "K";
            return "$" + n.toFixed(0);
        }

        async function fetchOkxPublicJson(pathAndQuery) {
            for (const base of OKX_BASE_URLS) {
                try {
                    const resp = await fetch(base + pathAndQuery, { cache: "no-store" });
                    if (!resp.ok) continue;
                    const js = await resp.json();
                    if (js && js.code === "0" && Array.isArray(js.data)) {
                        return js.data;
                    }
                } catch (_) {}
            }
            return null;
        }

        function tfToOkxBar(tfStr) {
            const low = String(tfStr || "15m").toLowerCase().trim();
            if (low === "10m" || low === "20m") return "5m";
            const allowed = new Set(["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"]);
            return allowed.has(low) ? low : "15m";
        }

        function calcEmaJs(vals, len) {
            if (!vals.length) return [];
            const k = 2 / (len + 1);
            const out = [vals[0]];
            for (let i = 1; i < vals.length; i++) {
                out.push(vals[i] * k + out[i - 1] * (1 - k));
            }
            return out;
        }

        function renderHaFibChart() {
            const canvas = document.getElementById("haFibCanvas");
            if (!canvas) return;
            const dpr = window.devicePixelRatio || 1;
            const rect = canvas.getBoundingClientRect();
            const w = Math.max(260, Math.floor(rect.width));
            const h = Math.max(180, Math.floor(rect.height));
            if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
                canvas.width = Math.floor(w * dpr);
                canvas.height = Math.floor(h * dpr);
            }
            const ctx = canvas.getContext("2d");
            ctx.save();
            ctx.scale(dpr, dpr);
            ctx.clearRect(0, 0, w, h);

            ctx.fillStyle = "#03060f";
            ctx.fillRect(0, 0, w, h);

            const padL = 10, padR = 64, padT = 26, padB = 22;
            const plotW = Math.max(40, w - padL - padR);
            const plotH = Math.max(40, h - padT - padB);

            ctx.strokeStyle = "rgba(34, 211, 238, 0.08)";
            ctx.lineWidth = 1;
            for (let r = 0; r <= 4; r++) {
                const gy = padT + (plotH * r) / 4;
                ctx.beginPath();
                ctx.moveTo(padL, gy);
                ctx.lineTo(padL + plotW, gy);
                ctx.stroke();
            }

            const candles = latestChartCandles;
            if (!Array.isArray(candles) || candles.length < 5) {
                ctx.fillStyle = "#64748b";
                ctx.font = "12px 'JetBrains Mono', monospace";
                ctx.fillText("Nacitavam zive sviecky z OKX...", padL + 16, padT + plotH / 2);
                ctx.restore();
                return;
            }

            const haList = [];
            for (let i = 0; i < candles.length; i++) {
                const c = candles[i];
                const o = Number(c[1]), hi = Number(c[2]), lo = Number(c[3]), cl = Number(c[4]);
                const haClose = (o + hi + lo + cl) / 4;
                const haOpen = i === 0 ? (o + cl) / 2 : (haList[i - 1].haOpen + haList[i - 1].haClose) / 2;
                const haHigh = Math.max(hi, haOpen, haClose);
                const haLow = Math.min(lo, haOpen, haClose);
                haList.push({ haOpen, haHigh, haLow, haClose, rawClose: cl });
            }

            const ema9 = calcEmaJs(haList.map(x => x.haClose), 9);
            const lookback = haList.slice(-24);
            let swingHigh = -Infinity, swingLow = Infinity;
            for (const item of lookback) {
                if (item.haHigh > swingHigh) swingHigh = item.haHigh;
                if (item.haLow < swingLow) swingLow = item.haLow;
            }
            const fibRatio = parseFloat(currentFibChoice || "0.786") || 0.786;
            const fibPrice = swingHigh - (swingHigh - swingLow) * fibRatio;

            let minP = Infinity, maxP = -Infinity;
            for (let i = 0; i < haList.length; i++) {
                if (haList[i].haLow < minP) minP = haList[i].haLow;
                if (haList[i].haHigh > maxP) maxP = haList[i].haHigh;
                if (ema9[i] < minP) minP = ema9[i];
                if (ema9[i] > maxP) maxP = ema9[i];
            }
            if (isFinite(fibPrice) && fibPrice > 0) {
                minP = Math.min(minP, fibPrice);
                maxP = Math.max(maxP, fibPrice);
            }
            const span = Math.max(1e-9, maxP - minP);
            minP -= span * 0.06;
            maxP += span * 0.06;
            const yOf = (price) => padT + (1 - (price - minP) / (maxP - minP)) * plotH;

            ctx.fillStyle = "#64748b";
            ctx.font = "10px 'JetBrains Mono', monospace";
            for (let r = 0; r <= 4; r++) {
                const pVal = maxP - ((maxP - minP) * r) / 4;
                const gy = padT + (plotH * r) / 4;
                ctx.fillText(formatPriceSmart(pVal), padL + plotW + 6, gy + 3);
            }

            if (isFinite(fibPrice) && fibPrice >= minP && fibPrice <= maxP) {
                const fy = yOf(fibPrice);
                ctx.save();
                ctx.setLineDash([5, 4]);
                ctx.strokeStyle = "#f59e0b";
                ctx.lineWidth = 1.25;
                ctx.beginPath();
                ctx.moveTo(padL, fy);
                ctx.lineTo(padL + plotW, fy);
                ctx.stroke();
                ctx.restore();
                ctx.fillStyle = "#f59e0b";
                ctx.font = "bold 10px 'JetBrains Mono', monospace";
                ctx.fillText("FIB " + fibRatio, padL + 6, fy - 4);
            }

            const count = haList.length;
            const stepX = plotW / Math.max(1, count);
            const bodyW = Math.max(2.5, Math.min(11, stepX * 0.62));

            for (let i = 0; i < count; i++) {
                const item = haList[i];
                const cx = padL + i * stepX + stepX / 2;
                const bull = item.haClose >= item.haOpen;
                const color = bull ? "#10b981" : "#f43f5e";

                ctx.strokeStyle = color;
                ctx.lineWidth = 1.15;
                ctx.beginPath();
                ctx.moveTo(cx, yOf(item.haHigh));
                ctx.lineTo(cx, yOf(item.haLow));
                ctx.stroke();

                const yTop = yOf(Math.max(item.haOpen, item.haClose));
                const yBot = yOf(Math.min(item.haOpen, item.haClose));
                const rectH = Math.max(1.5, yBot - yTop);
                ctx.fillStyle = color;
                ctx.fillRect(cx - bodyW / 2, yTop, bodyW, rectH);
            }

            ctx.strokeStyle = "#22d3ee";
            ctx.lineWidth = 1.65;
            ctx.beginPath();
            for (let i = 0; i < count; i++) {
                const cx = padL + i * stepX + stepX / 2;
                const ey = yOf(ema9[i]);
                if (i === 0) ctx.moveTo(cx, ey);
                else ctx.lineTo(cx, ey);
            }
            ctx.stroke();

            if (hoverCandleIdx !== null && hoverCandleIdx >= 0 && hoverCandleIdx < count) {
                const hItem = haList[hoverCandleIdx];
                const hx = padL + hoverCandleIdx * stepX + stepX / 2;
                const hy = yOf(hItem.haClose);
                ctx.strokeStyle = "rgba(241, 245, 249, 0.35)";
                ctx.setLineDash([3, 3]);
                ctx.beginPath();
                ctx.moveTo(hx, padT);
                ctx.lineTo(hx, padT + plotH);
                ctx.moveTo(padL, hy);
                ctx.lineTo(padL + plotW, hy);
                ctx.stroke();
                ctx.setLineDash([]);

                const infoEl = document.getElementById("chart-hover-info");
                if (infoEl) {
                    infoEl.textContent = "#" + (hoverCandleIdx + 1) + " · HA Close: " + formatPriceSmart(hItem.haClose) + " · EMA9: " + formatPriceSmart(ema9[hoverCandleIdx]);
                }
            }

            const lastHa = haList[count - 1];
            const lastEma = ema9[count - 1];
            const readoutEl = document.getElementById("chart-live-readout");
            if (readoutEl) {
                readoutEl.textContent = selectedChartCoin + "/USDC · HA " + formatPriceSmart(lastHa.haClose) + " · EMA9 " + formatPriceSmart(lastEma);
            }
            ctx.restore();
        }

        async function loadChartCandlesForCoin(coin) {
            selectedChartCoin = String(coin || "SOL").toUpperCase();
            document.querySelectorAll(".chart-coin-btn").forEach((btn) => {
                btn.classList.toggle("btn-active-pill", btn.dataset.coin === selectedChartCoin);
            });
            const tfPill = document.getElementById("chart-tf-pill");
            if (tfPill) tfPill.textContent = currentTf;
            const fibLbl = document.getElementById("chart-fib-label");
            if (fibLbl) fibLbl.textContent = currentFibChoice;

            const bar = tfToOkxBar(currentTf);
            const rows = await fetchOkxPublicJson("/api/v5/market/candles?instId=" + selectedChartCoin + "-USDC&bar=" + bar + "&limit=65");
            if (rows && rows.length) {
                latestChartCandles = rows.slice().reverse();
                renderHaFibChart();
            }
        }

        function selectChartCoin(coin) {
            loadChartCandlesForCoin(coin);
            const match = top24GainersCache.find((x) => x.coin === coin);
            if (match) {
                updateRadarMeta(match);
            }
        }

        function updateRadarMeta(item) {
            const pairEl = document.getElementById("radar-active-pair");
            const chgEl = document.getElementById("radar-active-chg");
            const volEl = document.getElementById("radar-active-vol");
            if (pairEl) pairEl.textContent = item.pair;
            if (chgEl) {
                chgEl.textContent = (item.chg24h >= 0 ? "+" : "") + item.chg24h.toFixed(2) + "%";
                chgEl.className = item.chg24h >= 0 ? "text-green" : "text-red";
            }
            if (volEl) volEl.textContent = formatCompactUsd(item.volUsd24h);
        }

        function computeBest5mPick(list) {
            if (!Array.isArray(list) || !list.length) return null;
            let best = null;
            for (const item of list) {
                const sc = latestScannerData[item.coin] || {};
                const chg = Number(item.chg24h || 0);
                const volM = Number(item.volUsd24h || 0) / 1e6;
                const isBull = sc.momentum === "SILNE" || sc.signal === "BUY" || sc.signal === "BULLISH";
                const overheated = chg > 45.0;
                let score = Math.min(25, Math.max(0, chg)) * 1.4 + Math.min(25, Math.log10(Math.max(1, volM)) * 10);
                if (isBull) score += 22;
                if (sc.signal === "BUY") score += 15;
                if (overheated) score -= 18;
                const reasons = [];
                reasons.push("24h " + (chg >= 0 ? "+" : "") + chg.toFixed(1) + "%");
                reasons.push("objem " + formatCompactUsd(item.volUsd24h));
                if (isBull) reasons.push("silny impulz");
                if (overheated) reasons.push("pozor na prehriatie");
                if (!best || score > best.score) {
                    best = { item, score, reason: reasons.join(" · ") };
                }
            }
            return best;
        }

        function focusTop5mPick() {
            if (!top5mPickSymbol) return;
            selectChartCoin(top5mPickSymbol);
            showToast("Vybrany 5m favorit: " + top5mPickSymbol + "/USDC", "ok");
        }

        function renderTop24GainersList() {
            const wrap = document.getElementById("top24-volume-list");
            if (!wrap) return;
            const pick = computeBest5mPick(top24GainersCache);
            const headlineEl = document.getElementById("top5m-pick-headline");
            const reasonEl = document.getElementById("top5m-pick-reason");
            const focusBtn = document.getElementById("top5m-focus-btn");
            if (pick && headlineEl && reasonEl) {
                top5mPickSymbol = pick.item.coin;
                headlineEl.textContent = "5M PORADCA: " + pick.item.pair + " (" + (pick.item.chg24h >= 0 ? "+" : "") + pick.item.chg24h.toFixed(2) + "%)";
                reasonEl.textContent = pick.reason;
                if (focusBtn) {
                    focusBtn.style.display = "inline-flex";
                    focusBtn.textContent = "GRAF " + pick.item.coin;
                }
            }

            if (!top24GainersCache.length) {
                wrap.innerHTML = '<div class="top24-row"><b>--/USDC</b><span>--</span><span>Ziadne USDC spot pary</span><span>--</span></div>';
                return;
            }
            const maxVol = Math.max(...top24GainersCache.map((x) => x.volUsd24h || 1), 1);
            wrap.innerHTML = top24GainersCache.slice(0, 10).map((item, idx) => {
                const pctWidth = Math.max(8, Math.min(100, ((item.volUsd24h || 0) / maxVol) * 100));
                const isSel = item.coin === selectedChartCoin;
                const chgSign = item.chg24h >= 0 ? "+" : "";
                const chgCls = item.chg24h >= 0 ? "text-green" : "text-red";
                return (
                    '<div class="top24-row' + (isSel ? ' selected-pair' : '') + '" onclick="selectChartCoin(\'' + item.coin + '\')">' +
                        '<div><b>' + item.pair + '</b><span class="gainer-subname">' + formatCompactUsd(item.volUsd24h) + '</span></div>' +
                        '<span class="' + chgCls + '">' + chgSign + item.chg24h.toFixed(2) + '%</span>' +
                        '<div><span>' + formatPriceSmart(item.last) + '</span><div class="vol-meter-track"><div class="vol-meter-fill" style="width:' + pctWidth.toFixed(1) + '%"></div></div></div>' +
                        '<span class="text-cyan">#' + (idx + 1) + ' GAIN</span>' +
                    '</div>'
                );
            }).join("");
        }

        async function refreshOkxTop24Volume(notify = false) {
            const tickers = await fetchOkxPublicJson("/api/v5/market/tickers?instType=SPOT");
            if (!tickers) return;
            const parsed = [];
            for (const t of tickers) {
                const inst = String(t.instId || "");
                if (!inst.endsWith("-USDC")) continue;
                const coin = inst.split("-")[0];
                if (EXCLUDED_SPOT_COINS.has(coin)) continue;
                const last = Number(t.last || 0);
                const open24 = Number(t.open24h || 0);
                const volCcy24h = Number(t.volCcy24h || 0);
                if (last <= 0 || volCcy24h < 100000) continue;
                const chg24h = open24 > 0 ? ((last - open24) / open24) * 100 : 0;
                parsed.push({
                    coin,
                    pair: coin + "/USDC",
                    last,
                    chg24h,
                    volUsd24h: volCcy24h,
                });
            }
            parsed.sort((a, b) => b.chg24h - a.chg24h);
            top24GainersCache = parsed.slice(0, 12);
            const tagEl = document.getElementById("top24-updated-tag");
            if (tagEl) {
                tagEl.textContent = "Sync " + new Date().toLocaleTimeString("sk-SK");
            }
            if (top24GainersCache.length) {
                const activeItem = top24GainersCache.find((x) => x.coin === selectedChartCoin) || top24GainersCache[0];
                updateRadarMeta(activeItem);
            }
            renderTop24GainersList();
            if (notify) showToast("OKX 24h USDC Top Gainers aktualizovani", "ok");
        }

        function renderShadowTradesTable(shadowInfo) {
            const body = document.getElementById("shadow-trades-body");
            const badge = document.getElementById("shadow-badge-detail");
            const sumEl = document.getElementById("shadow-sim-summary");
            const hdrWr = document.getElementById("header-shadow-wr");
            if (!shadowInfo) return;

            const wrTxt = Number(shadowInfo.win_rate || 0).toFixed(1) + "% (" + Number(shadowInfo.wins || 0) + "W / " + Number(shadowInfo.losses || 0) + "L)";
            if (hdrWr) {
                hdrWr.textContent = wrTxt;
                hdrWr.className = Number(shadowInfo.net_pnl || 0) >= 0 ? "telemetry-val" : "text-red";
            }
            if (badge) {
                badge.textContent = "WR: " + wrTxt + " · Otvorene: " + Number(shadowInfo.open_count || 0) + " · Cisty PnL: " + (Number(shadowInfo.net_pnl || 0) >= 0 ? "+" : "") + Number(shadowInfo.net_pnl || 0).toFixed(2) + " $";
            }
            if (sumEl) {
                sumEl.textContent =
                    "Shadow Pine simulator (" + (shadowInfo.enabled ? "ZAPNUTY" : "VYPNUTY") +
                    " · Filtre: " + (document.getElementById("pine-shadow-filters")?.checked ? "ON" : "OFF") +
                    " · AI ucenie: " + (shadowInfo.learn_ai ? "ON" : "OFF") +
                    ") · WR: " + wrTxt +
                    " · Otvorene: " + Number(shadowInfo.open_count || 0) +
                    " · Cisty PnL: " + (Number(shadowInfo.net_pnl || 0) >= 0 ? "+" : "") + Number(shadowInfo.net_pnl || 0).toFixed(2) + " $" +
                    " · Súbor: " + (shadowInfo.file || "shadow_pine_trades.json");
            }

            if (!body) return;
            const trades = Array.isArray(shadowInfo.recent_trades) ? shadowInfo.recent_trades : [];
            if (!trades.length) {
                body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete imaginarne Pine obchody.</td></tr>';
                return;
            }
            body.innerHTML = trades.map((t) => {
                const pnlU = Number(t.pnl_usdc || 0);
                const pnlP = Number(t.pnl_pct || 0);
                const cls = pnlU >= 0 ? "text-green" : "text-red";
                const sign = pnlU >= 0 ? "+" : "";
                return (
                    "<tr>" +
                        "<td>" + (t.time || "--") + "</td>" +
                        "<td><b>" + (t.symbol || "--") + "</b> <span style='color:var(--text-muted)'>(" + (t.tf || "") + ")</span></td>" +
                        "<td>" + (t.mode || "--") + "</td>" +
                        "<td>" + formatPriceSmart(t.entry_price) + " &rarr; " + formatPriceSmart(t.exit_price) + "</td>" +
                        "<td>" + (t.reason || "--") + "</td>" +
                        "<td class='" + cls + "'>" + sign + pnlP.toFixed(2) + "% (" + sign + pnlU.toFixed(2) + " $)</td>" +
                    "</tr>"
                );
            }).join("");
        }

        function setScannerFilter(f) {
            scannerFilter = f;
            ["ALL", "BUY", "POS"].forEach((k) => {
                const b = document.getElementById("filter-" + k.toLowerCase());
                if (b) b.classList.toggle("btn-active-pill", k === f);
            });
            renderScannerTable();
        }

        function renderScannerTable() {
            const body = document.getElementById("scanner-body");
            if (!body) return;
            const q = (document.getElementById("scanner-search")?.value || "").trim().toUpperCase();
            const entries = Object.entries(latestScannerData || {}).filter(([coin, info]) => {
                if (!info || !info.symbol) return false;
                if (q && !info.symbol.toUpperCase().includes(q) && !coin.toUpperCase().includes(q)) return false;
                const inPos = Boolean(latestActiveTrades[coin]);
                if (scannerFilter === "BUY") return info.signal === "BUY" || String(info.exec_signal || "").includes("NAKUPIT");
                if (scannerFilter === "POS") return inPos;
                return true;
            });

            if (!entries.length) {
                body.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne pary zodpovedajuce filtru.</td></tr>';
                return;
            }

            body.innerHTML = entries.map(([coin, info]) => {
                const sig = info.signal || "CAKA";
                const sigCls = sig === "BUY" ? "text-green" : (sig === "SELL" || sig === "BLOK" || sig === "CERVENA HA" ? "text-red" : (sig === "BULLISH" ? "text-cyan" : "text-yellow"));
                return (
                    "<tr>" +
                        "<td><b>" + info.symbol + "</b></td>" +
                        "<td>" + formatPriceSmart(info.price) + "</td>" +
                        "<td>" + Number(info.oscillator || 0).toFixed(2) + "</td>" +
                        "<td>" + (info.impulse || "--") + "</td>" +
                        "<td>" + (info.ai_score || "--") + "</td>" +
                        "<td>" + (info.trade_status || "---") + "</td>" +
                        "<td>" + (info.be_status || "--") + "</td>" +
                        "<td>" + (info.ttp_status || "--") + "</td>" +
                        "<td>" + (info.ts_status || "--") + "</td>" +
                        "<td class='" + sigCls + "'>" + (info.exec_signal || sig) + "</td>" +
                    "</tr>"
                );
            }).join("");
        }

        function setLogFilter(cat) {
            logFilter = cat;
            ["ALL", "TRADE", "FILTER", "ERROR"].forEach((k) => {
                const btn = document.getElementById("log-filter-" + k);
                if (btn) btn.classList.toggle("btn-active-pill", k === cat);
            });
            renderLogs();
        }

        function renderLogs() {
            const box = document.getElementById("logs-container");
            if (!box) return;
            const filtered = (latestLogEntries || []).filter((e) => {
                if (!e) return false;
                if (logFilter === "ALL") return true;
                return (e.category || "INFO") === logFilter;
            });
            if (!filtered.length) {
                box.innerHTML = '<div class="log-line">Ziadne zaznamy pre zvoleny filter.</div>';
                return;
            }
            box.innerHTML = filtered.slice(0, 120).map((e) => {
                const cat = e.category || "INFO";
                const cls = cat === "ERROR" ? "text-red" : (cat === "TRADE" ? "text-green" : (cat === "FILTER" ? "text-yellow" : ""));
                return '<div class="log-line ' + cls + '">' + (e.line || "") + "</div>";
            }).join("");
        }

        async function postAction(url, confirmTitle = null, confirmText = null) {
            if (confirmTitle && confirmText) {
                const ok = await askConfirmation(confirmTitle, confirmText);
                if (!ok) return null;
            }
            try {
                const res = await fetch(url, { method: "POST" });
                const js = await res.json();
                if (js.status === "success") {
                    await refreshStatus();
                    return js;
                }
                showToast(js.message || "Akcia zlyhala.", "err");
                return js;
            } catch (e) {
                showToast("Chyba komunikacie: " + e, "err");
                return null;
            }
        }

        async function toggleBot() {
            const js = await postAction("/api/toggle-bot");
            if (js && js.status === "success") showToast("Bot: " + (js.is_bot_active ? "AKTIVNY" : "POZASTAVENY"), "ok");
        }

        async function toggleBtcFilter() {
            const js = await postAction("/api/toggle-btc-filter");
            if (js && js.status === "success") showToast("BTC filter: " + (js.use_btc_filter ? "ZAPNUTY" : "VYPNUTY"), "ok");
        }

        async function toggleCompounding() {
            const js = await postAction("/api/toggle-compounding");
            if (js && js.status === "success") showToast("Auto-Compounding: " + (js.compounding_enabled ? "ZAPNUTY" : "VYPNUTY"), "ok");
        }

        async function setTf(tf) {
            const js = await postAction("/api/set-tf/" + encodeURIComponent(tf));
            if (js && js.status === "success") {
                currentTf = js.tf || tf.toUpperCase();
                loadChartCandlesForCoin(selectedChartCoin);
                showToast("Timeframe zmeneny na " + currentTf, "ok");
            }
        }

        async function setParallel(n) {
            const js = await postAction("/api/set-parallel/" + n);
            if (js && js.status === "success") showToast("Paralelne pozicie: " + n + "x", "ok");
        }

        async function setBudget(amt) {
            const js = await postAction("/api/set-budget/" + amt);
            if (js && js.status === "success") showToast("Strop rozpoctu: " + amt, "ok");
        }

        async function manualBuyCustom() {
            const inp = document.getElementById("custom-coin");
            const coin = (inp?.value || "").trim().toUpperCase();
            if (!coin) {
                showToast("Zadajte ticker coinu (napr. SOL, SUI).", "err");
                return;
            }
            const js = await postAction("/api/manual-buy/" + encodeURIComponent(coin));
            if (js && js.status === "success") {
                if (inp) inp.value = "";
                showToast("Manualny nakup odoslany: " + js.symbol, "ok");
            }
        }

        async function sellSingleCoin(coin) {
            await postAction("/api/sell-coin/" + encodeURIComponent(coin), "Rucny predaj", "Zatvorit poziciu " + coin + "-USDC?");
        }

        async function sellNow() {
            await postAction("/api/sell-now", "Zatvorit vsetky pozicie", "Naozaj chcete okamzite predat vsetky otvorene pozicie?");
        }

        async function manualTrainAi() {
            const js = await postAction("/api/train-ai");
            if (js && js.status === "success") showToast("AI model dotrenovany.", "ok");
        }

        async function cleanResetLearning() {
            const js = await postAction("/api/clean-reset-learning", "Cisty reset ucenia", "Vymazat historiu, AI pamat aj shadow obchody a zacat cisty zber?");
            if (js && js.status === "success") showToast("Cisty reset ucenia dokonceny.", "ok");
        }

        async function clearSystemLogs() {
            const js = await postAction("/api/clear-logs");
            if (js && js.status === "success") showToast("Logy precistene.", "ok");
        }

        async function savePineSettings() {
            const payload = {
                mode_choice: document.getElementById("pine-mode")?.value || "ALL_GREEN",
                fib_choice: document.getElementById("pine-fib-choice")?.value || "0.786",
                require_green_ha_buy: Boolean(document.getElementById("pine-green-ha")?.checked),
                require_bull_tf_buy: Boolean(document.getElementById("pine-require-bull")?.checked),
                require_sell_before_rebuy: Boolean(document.getElementById("pine-sell-before-rebuy")?.checked),
                use_ai_filter: Boolean(document.getElementById("pine-use-ai")?.checked),
                use_fixed_sl: Boolean(document.getElementById("pine-use-fixed-sl")?.checked),
                fixed_sl_pct: parseFloat(document.getElementById("pine-fixed-sl-pct")?.value || "1.5"),
                use_fixed_tp: Boolean(document.getElementById("pine-use-fixed-tp")?.checked),
                fixed_tp_pct: parseFloat(document.getElementById("pine-fixed-tp-pct")?.value || "1.2"),
                use_ha_exit: Boolean(document.getElementById("pine-use-ha-exit")?.checked),
                ha_exit_consecutive: parseInt(document.getElementById("pine-ha-consec")?.value || "2", 10),
                sell_on_osc_reversal: Boolean(document.getElementById("pine-use-osc-sell")?.checked),
                simulate_fees: Boolean(document.getElementById("pine-sim-fees")?.checked),
                taker_fee_pct: parseFloat(document.getElementById("pine-taker-fee")?.value || "0.10"),
                use_trailing: Boolean(document.getElementById("pine-use-trailing")?.checked),
                trail_pct: parseFloat(document.getElementById("pine-trail-pct")?.value || "1.5"),
                use_breakeven: Boolean(document.getElementById("pine-use-be")?.checked),
                be_trigger_pct: parseFloat(document.getElementById("pine-be-trigger")?.value || "1.2"),
                use_trailing_tp: Boolean(document.getElementById("pine-use-ttp")?.checked),
                ttp_trigger_pct: parseFloat(document.getElementById("pine-ttp-trigger")?.value || "1.2"),
                ttp_callback_pct: parseFloat(document.getElementById("pine-ttp-callback")?.value || "0.4"),
                shadow_sim_enabled: Boolean(document.getElementById("pine-shadow-enabled")?.checked),
                shadow_pine_use_filters: Boolean(document.getElementById("pine-shadow-filters")?.checked),
                shadow_learn_ai: Boolean(document.getElementById("pine-shadow-learn")?.checked),
                fast_len: parseInt(document.getElementById("pine-fast-len")?.value || "5", 10),
                slow_len: parseInt(document.getElementById("pine-slow-len")?.value || "20", 10),
                signal_len: parseInt(document.getElementById("pine-signal-len")?.value || "9", 10),
                pred_look: parseInt(document.getElementById("pine-pred-look")?.value || "3", 10),
                pivot_len: parseInt(document.getElementById("pine-pivot-len")?.value || "2", 10),
                strict_buy_filter: Boolean(document.getElementById("pine-strict-filter")?.checked),
                block_sideways_buy: Boolean(document.getElementById("pine-block-sideways")?.checked),
                min_rel_volume: parseFloat(document.getElementById("pine-min-rel-vol")?.value || "0"),
                use_anti_chase: Boolean(document.getElementById("pine-anti-chase")?.checked),
                max_candle_pump_pct: parseFloat(document.getElementById("pine-max-pump")?.value || "0.9"),
                max_ema9_dist_pct: parseFloat(document.getElementById("pine-max-ema-dist")?.value || "0.7"),
                max_upper_wick_ratio: parseFloat(document.getElementById("pine-max-wick")?.value || "0.45"),
                max_entry_slip_pct: parseFloat(document.getElementById("pine-max-slip")?.value || "0.35"),
                ai_min_prob: parseFloat(document.getElementById("pine-ai-min-prob")?.value || "0.38"),
            };

            try {
                const res = await fetch("/api/update-pine-settings", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const js = await res.json();
                if (js.status === "success") {
                    const stEl = document.getElementById("pine-save-status");
                    if (stEl) stEl.textContent = "Ulozene o " + new Date().toLocaleTimeString("sk-SK");
                    currentFibChoice = js.pine_settings?.fib_choice || payload.fib_choice;
                    renderHaFibChart();
                    await refreshStatus();
                    showToast("Nastavenia ulozene.", "ok");
                } else {
                    showToast(js.message || "Chyba ukladania.", "err");
                }
            } catch (e) {
                showToast("Chyba: " + e, "err");
            }
        }

        async function refreshStatus() {
            try {
                const res = await fetch("/api/status", { cache: "no-store" });
                if (!res.ok) return;
                const d = await res.json();

                isBotActive = Boolean(d.is_bot_active);
                currentTf = d.tf || currentTf;
                maxParallel = Number(d.settings?.max_parallel || maxParallel);
                maxBudgetCap = Number(d.settings?.max_budget_cap || maxBudgetCap);
                compoundingEnabled = Boolean(d.settings?.compounding_enabled);
                useBtcFilter = Boolean(d.settings?.use_btc_filter);
                currentFibChoice = d.settings?.fib_choice || currentFibChoice;
                latestScannerData = d.scanner || {};
                latestActiveTrades = d.active_trades || {};
                latestLogEntries = d.log_entries || [];

                const balEl = document.getElementById("header-balance");
                if (balEl) balEl.textContent = Number(d.balance || 0).toFixed(2) + " " + (d.balance_ccy || "USDC");
                const tfEl = document.getElementById("header-tf");
                if (tfEl) tfEl.textContent = currentTf;
                const fibEl = document.getElementById("header-fib");
                if (fibEl) fibEl.textContent = currentFibChoice;
                const slEl = document.getElementById("header-sl");
                if (slEl) slEl.textContent = d.settings?.use_fixed_sl ? ("-" + Number(d.settings.fixed_sl_pct || 1.5).toFixed(1) + "%") : "OFF";

                const ai = d.ai_state || {};
                const aiRead = d.ai_readiness || {};
                const hdrAi = document.getElementById("header-ai");
                if (hdrAi) {
                    hdrAi.textContent = (ai.samples_count || 0) >= 10 ? ("Presnost " + Number(ai.accuracy_train || 0).toFixed(1) + "% (" + (ai.samples_count || 0) + " vz.)") : "Priprava...";
                }
                const hdrLearned = document.getElementById("header-ai-learned");
                if (hdrLearned) {
                    const lCnt = Number(ai.live_learned_count || 0);
                    const lWins = Number(ai.live_wins_count || 0);
                    hdrLearned.textContent = lCnt + " obchodov (" + lWins + "W / " + Math.max(0, lCnt - lWins) + "L)";
                }

                const readPct = Number(aiRead.readiness_pct || 0);
                const remTrades = Number(aiRead.remaining_trades_to_80 || 0);
                const probTxt = ai.last_prob !== null && ai.last_prob !== undefined ? ((Number(ai.last_prob) * 100).toFixed(1) + "%") : "--";
                const aiSumEl = document.getElementById("ai-learned-summary");
                if (aiSumEl) {
                    aiSumEl.textContent =
                        "AI naucenie: " + readPct.toFixed(1) + "% / ciel 80% (chyba ~" + remTrades + " obchodov) | " +
                        "Ulozene obchody: " + Number(ai.live_learned_count || 0) + " (" + Number(ai.live_wins_count || 0) + "W / " +
                        Math.max(0, Number(ai.live_learned_count || 0) - Number(ai.live_wins_count || 0)) + "L) | Pravdepodobnost: " + probTxt;
                }
                const readBar = document.getElementById("ai-readiness-bar");
                if (readBar) readBar.style.width = Math.min(100, Math.max(0, readPct)) + "%";

                renderShadowTradesTable(d.shadow_simulator);
                updateCenterAiLearningCard(d);

                const botBtn = document.getElementById("bot-btn");
                if (botBtn) {
                    botBtn.textContent = isBotActive ? "ACTIVE" : "PAUSED";
                    botBtn.className = "btn " + (isBotActive ? "btn-on" : "btn-off");
                }
                const btcBtn = document.getElementById("btc-btn");
                if (btcBtn) {
                    btcBtn.textContent = "BTC: " + (useBtcFilter ? "ON" : "OFF");
                    btcBtn.className = "btn " + (useBtcFilter ? "btn-on" : "btn-off");
                }
                const compBtn = document.getElementById("compounding-btn");
                if (compBtn) {
                    compBtn.textContent = "COMPOUND: " + (compoundingEnabled ? "ON" : "OFF");
                    compBtn.classList.toggle("btn-active-pill", compoundingEnabled);
                }

                document.querySelectorAll(".tf-btn").forEach((b) => {
                    b.classList.toggle("btn-active-pill", String(b.dataset.tf || "").toUpperCase() === String(currentTf).toUpperCase());
                });
                document.querySelectorAll(".parallel-btn").forEach((b) => {
                    b.classList.toggle("btn-active-pill", Number(b.dataset.val) === maxParallel);
                });
                document.querySelectorAll(".budget-btn").forEach((b) => {
                    b.classList.toggle("btn-active-pill", Number(b.dataset.val) === maxBudgetCap);
                });

                const stageEl = document.getElementById("current-stage");
                if (stageEl) stageEl.textContent = d.current_stage || "";
                const updEl = document.getElementById("last-update-tag");
                if (updEl) updEl.textContent = "Aktualizacia: " + (d.server_time || "--:--:--");

                const regBadge = document.getElementById("market-regime-badge");
                if (regBadge) {
                    const reg = String(d.market_regime || "BULL").toUpperCase();
                    regBadge.textContent = d.is_sideways_market || reg === "SIDEWAYS" ? "BOCNY TRH" : (reg === "BEAR" ? "MEDVEDI TRH" : "BYCI TRH");
                    regBadge.className = "regime-badge " + (d.is_sideways_market || reg === "SIDEWAYS" ? "regime-sideways" : (reg === "BEAR" ? "regime-bear" : "regime-bull"));
                }

                const st = d.stats || {};
                const wrEl = document.getElementById("stat-winrate");
                if (wrEl) wrEl.textContent = Number(st.win_rate || 0).toFixed(1) + "%";
                const trEl = document.getElementById("stat-trades");
                if (trEl) trEl.textContent = String(st.total_trades || 0);
                const wlEl = document.getElementById("stat-winloss");
                if (wlEl) wlEl.textContent = (st.wins || 0) + "W / " + (st.losses || 0) + "L";
                const pnlEl = document.getElementById("stat-pnl");
                const netPnl = Number(st.total_pnl || 0);
                if (pnlEl) {
                    pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                    pnlEl.className = "stat-value " + (netPnl >= 0 ? "text-green" : "text-red");
                }
                const pnlSub = document.getElementById("stat-pnl-sub");
                if (pnlSub) {
                    const gPnl = Number(st.gross_pnl || 0);
                    const tFee = Number(st.total_fees || 0);
                    pnlSub.textContent = "Hruby: " + (gPnl >= 0 ? "+" : "") + gPnl.toFixed(2) + " $ | Poplatky: -" + tFee.toFixed(2) + " $";
                }

                const activeKeys = Object.keys(latestActiveTrades);
                const sellAllBtn = document.getElementById("sell-btn");
                if (sellAllBtn) sellAllBtn.disabled = activeKeys.length === 0;
                const posCountEl = document.getElementById("active-positions-count");
                if (posCountEl) posCountEl.textContent = activeKeys.length + " / " + maxParallel;

                const actBody = document.getElementById("active-trades-body");
                if (actBody) {
                    if (!activeKeys.length) {
                        actBody.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne otvorene pozicie.</td></tr>';
                    } else {
                        actBody.innerHTML = activeKeys.map((coin) => {
                            const t = latestActiveTrades[coin];
                            const netP = Number(t.live_pnl_pct || 0);
                            const netU = Number(t.live_pnl_usdc || 0);
                            const grU = Number(t.gross_pnl_usdc || 0);
                            const feeU = Number(t.est_total_fee_usdc || 0);
                            const cls = netU >= 0 ? "text-green" : "text-red";
                            const sign = netU >= 0 ? "+" : "";
                            const prot = [
                                t.use_fixed_sl ? ("SL " + formatPriceSmart(t.fixed_sl_price)) : null,
                                t.ttp_active && t.ttp_stop_price ? ("TTP " + formatPriceSmart(t.ttp_stop_price)) : null,
                                t.trail_stop_price ? ("TS " + formatPriceSmart(t.trail_stop_price)) : null,
                                t.be_active ? "BE" : null,
                            ].filter(Boolean).join(" · ") || "--";
                            return (
                                "<tr>" +
                                    "<td><b>" + (t.market_pair || coin + "-USDC") + "</b></td>" +
                                    "<td>" + formatPriceSmart(t.entry_price) + "</td>" +
                                    "<td>" + formatPriceSmart(t.current_price) + "</td>" +
                                    "<td>" + Number(t.amount || 0).toFixed(4) + "</td>" +
                                    "<td>" + Number(t.invested_usdc || 0).toFixed(2) + " $</td>" +
                                    "<td>-" + feeU.toFixed(2) + " $</td>" +
                                    "<td class='" + cls + "'>" + sign + netP.toFixed(2) + "% (" + sign + netU.toFixed(2) + " $)</td>" +
                                    "<td>" + (grU >= 0 ? "+" : "") + grU.toFixed(2) + " $</td>" +
                                    "<td>" + prot + "</td>" +
                                    "<td><button class='btn btn-mini btn-sell' onclick='sellSingleCoin(\"" + coin + "\")'>SELL</button></td>" +
                                "</tr>"
                            );
                        }).join("");
                    }
                }

                renderScannerTable();
                renderTop24GainersList();

                const histBody = document.getElementById("history-body");
                if (histBody) {
                    const hist = Array.isArray(d.history) ? d.history : [];
                    if (!hist.length) {
                        histBody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne uzavrete obchody.</td></tr>';
                    } else {
                        histBody.innerHTML = hist.slice(0, 40).map((h) => {
                            const netU = Number(h.pnl_usdc || 0);
                            const netP = Number(h.pnl_pct || 0);
                            const grU = Number(h.gross_pnl_usdc || netU);
                            const feeU = Number(h.fee_usdc || 0);
                            const cls = netU >= 0 ? "text-green" : "text-red";
                            const sign = netU >= 0 ? "+" : "";
                            return (
                                "<tr>" +
                                    "<td>" + (h.time || "--") + "</td>" +
                                    "<td><b>" + (h.symbol || "--") + "</b></td>" +
                                    "<td>" + (h.reason || "--") + "</td>" +
                                    "<td class='" + cls + "'>" + sign + netP.toFixed(2) + "% (" + sign + netU.toFixed(2) + " $)</td>" +
                                    "<td>" + (grU >= 0 ? "+" : "") + grU.toFixed(2) + " $</td>" +
                                    "<td>-" + feeU.toFixed(2) + " $</td>" +
                                "</tr>"
                            );
                        }).join("");
                    }
                }

                const retEl = document.getElementById("log-retention-info");
                if (retEl) {
                    retEl.textContent = "Retencia: 2h (" + Number(d.log_24h_count || 0) + " v 24h) · Cistenie: " + (d.last_log_prune || "--");
                }
                renderLogs();
            } catch (_) {}
        }

        function updateCenterAiLearningCard(d) {
            const sh = d.shadow_simulator || {};
            const ai = d.ai_state || {};
            const read = d.ai_readiness || {};
            const total = Number(sh.total_trades || 0);
            const openCnt = Number(sh.open_count || 0);
            const wins = Number(sh.wins || 0);
            const losses = Number(sh.losses || 0);
            const wr = Number(sh.win_rate || 0);
            const netPnl = Number(sh.net_pnl || 0);
            const recent = Array.isArray(sh.recent_trades) ? sh.recent_trades : [];
            const avgPct = total > 0
                ? (recent.reduce((acc, item) => acc + Number(item.pnl_pct || 0), 0) / Math.min(total, Math.max(1, recent.length)))
                : 0.0;

            const tfPill = document.getElementById("ai-card-tf-pill");
            if (tfPill) tfPill.textContent = d.tf || currentTf;

            const totEl = document.getElementById("ai-card-shadow-total");
            if (totEl) totEl.textContent = String(total);
            const openEl = document.getElementById("ai-card-shadow-open");
            if (openEl) openEl.textContent = "Otvorené: " + openCnt;

            const wrEl = document.getElementById("ai-card-shadow-wr");
            if (wrEl) wrEl.textContent = wr.toFixed(1) + "%";
            const wlEl = document.getElementById("ai-card-shadow-wl");
            if (wlEl) wlEl.textContent = wins + "W / " + losses + "L";

            const avgEl = document.getElementById("ai-card-shadow-avg");
            if (avgEl) {
                avgEl.textContent = (avgPct >= 0 ? "+" : "") + avgPct.toFixed(2) + "%";
                avgEl.className = "stat-value " + (avgPct >= 0 ? "text-green" : "text-red");
            }
            const pnlEl = document.getElementById("ai-card-shadow-pnl");
            if (pnlEl) pnlEl.textContent = "Spolu: " + (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";

            const probEl = document.getElementById("ai-card-prob");
            if (probEl) {
                probEl.textContent = (ai.last_prob !== null && ai.last_prob !== undefined)
                    ? ((Number(ai.last_prob) * 100).toFixed(1) + "%")
                    : "--";
            }
            const modeEl = document.getElementById("ai-card-mode");
            if (modeEl) modeEl.textContent = read.advisor_mode || "ZBIERA VZORY";

            const memEl = document.getElementById("ai-card-memory");
            if (memEl) memEl.textContent = Number(ai.live_learned_count || 0) + " / " + Number(ai.samples_count || 0) + " vz.";

            const facEl = document.getElementById("ai-card-factors");
            if (facEl) facEl.textContent = ai.last_factors || "--";

            const rPct = Number(read.readiness_pct || 0);
            const rBar = document.getElementById("ai-card-readiness-bar");
            if (rBar) rBar.style.width = Math.min(100, Math.max(0, rPct)) + "%";
            const rTxt = document.getElementById("ai-card-readiness-txt");
            if (rTxt) rTxt.textContent = "Pripravenosť AI: " + rPct.toFixed(1) + "% / cieľ " + Number(read.target_pct || 80).toFixed(0) + "%";

            const lastTrEl = document.getElementById("ai-card-last-trade");
            if (lastTrEl) {
                if (recent.length > 0) {
                    const lt = recent[0];
                    lastTrEl.textContent = "Posledný: " + (lt.symbol || "") + " (" + (Number(lt.pnl_pct || 0) >= 0 ? "+" : "") + Number(lt.pnl_pct || 0).toFixed(2) + "%)";
                } else {
                    lastTrEl.textContent = "Posledný shadow: --";
                }
            }
        }

        const canvasEl = document.getElementById("haFibCanvas");
        if (canvasEl) {
            canvasEl.addEventListener("mousemove", (ev) => {
                if (!latestChartCandles.length) return;
                const rect = canvasEl.getBoundingClientRect();
                const padL = 10, padR = 64;
                const plotW = Math.max(40, rect.width - padL - padR);
                const relX = ev.clientX - rect.left - padL;
                const stepX = plotW / Math.max(1, latestChartCandles.length);
                const idx = Math.floor(relX / stepX);
                if (idx >= 0 && idx < latestChartCandles.length) {
                    hoverCandleIdx = idx;
                    renderHaFibChart();
                }
            });
            canvasEl.addEventListener("mouseleave", () => {
                hoverCandleIdx = null;
                renderHaFibChart();
            });
            window.addEventListener("resize", () => renderHaFibChart());
            loadChartCandlesForCoin(selectedChartCoin);
            setInterval(() => loadChartCandlesForCoin(selectedChartCoin), 15000);
        }

        refreshOkxTop24Volume(false);
        refreshStatus();

        setInterval(refreshStatus, 4000);
        setInterval(() => refreshOkxTop24Volume(false), 25000);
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


@app.get("/api/shadow-trades")
async def api_shadow_trades():
    stats = calculate_shadow_stats()
    stats["open_trades"] = SHADOW_OPEN_TRADES
    stats["recent_trades"] = SHADOW_CLOSED_TRADES[:60]
    return JSONResponse(stats)


@app.get("/api/ai-simulator-status")
async def api_ai_simulator_status():
    stats = calculate_shadow_stats()
    ai_clean = {k: v for k, v in AI_STATE.items() if not k.startswith("_")}
    recent = SHADOW_CLOSED_TRADES[:60]
    avg_pct = (
        sum(safe_float(t.get("pnl_pct"), 0.0) for t in recent) / len(recent)
        if recent
        else 0.0
    )
    return JSONResponse({
        "tf": CURRENT_TIMEFRAME,
        "shadow": {
            **stats,
            "avg_pnl_pct": round(avg_pct, 2),
            "open_trades": SHADOW_OPEN_TRADES,
            "recent_trades": recent,
        },
        "ai_state": ai_clean,
        "ai_readiness": compute_ai_readiness_info(),
    })


@app.get("/api/status")
async def get_status():
    _prune_old_logs()
    balance = await fetch_account_capital("USDC")
    ai_clean = {k: v for k, v in AI_STATE.items() if not k.startswith("_")}
    shadow_info = calculate_shadow_stats()
    shadow_info["recent_trades"] = SHADOW_CLOSED_TRADES[:40]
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
        "shadow_simulator": shadow_info,
        "ai_state": ai_clean,
        "ai_readiness": compute_ai_readiness_info(),
        "settings": get_pine_settings_dict(),
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:60],
        "log_entries": SYSTEM_LOG_ENTRIES[:120],
        "log_24h_count": len(SYSTEM_LOG_24H_ENTRIES),
        "last_log_prune": LAST_LOG_PRUNE_STR,
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
