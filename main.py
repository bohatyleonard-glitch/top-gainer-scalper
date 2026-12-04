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

# --- OKX KLUCE & BEZPECNOST (NACITAVAJU SA Z ENV PREMENNYCH) ---
OKX_API_KEY = os.getenv("OKX_API_KEY", "").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "").strip()

# --- TELEGRAM NOTIFIKACIE & INTERAKTIVNY BOT ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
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
        return "/var/data/apex_clean_engine_state.json"
    except Exception:
        return "apex_clean_engine_state.json"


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
CURRENT_TIMEFRAME = "8M"
CURRENT_STAGE = "SYS.STATUS // QUANTUM SAR+T3 CORE ONLINE · SCANNING SECTORS..."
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
    "reentry_cooldown_sec": 120,
    "simulate_fees": True,
    "taker_fee_pct": 0.10,
    # --- PARAMETRE STRATEGIE A RIADENIA RIZIKA ---
    "use_ha_indicators": True,
    "sar_start": 0.025,
    "sar_inc": 0.025,
    "sar_max": 0.200,
    "sar_entry_window": 3,   # Povolit vstup az do 3 sviecok po preklopeni SAR, ak sa prida T3
    "use_ema_filter": False,
    "ema_len": 200,
    "use_t3_filter": True,
    "t3_fast_len": 8,
    "t3_slow_len": 13,
    "use_adx_filter": True,
    "adx_min": 20.0,
    "use_sar_exit": True,
    "use_tp": True,
    "tp_pct": 1.10,
    "use_sl": True,
    "sl_pct": 1.50,
    "use_be": True,
    "be_trigger_pct": 0.70,
    "be_offset_pct": 0.25,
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
    global SETTINGS, ACTIVE_TRADES, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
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


# ==============================================================================
# OKX API KOMUNIKACIA (VEREJNE TRHOVE DATA + SUKROMNY UCET)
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


def _fetch_paginated_raw_candles(inst_id: str, src_bar: str, total_needed: int) -> list:
    """Stiahne az do 600 surovych sviecok cez strankovanie OKX (after=ts), aby mala EMA200 dostatok dat aj na 8M."""
    collected: list = []
    after_ts = ""
    pages = max(1, min(3, math.ceil(total_needed / 300)))
    for _ in range(pages):
        q = f"/api/v5/market/candles?instId={inst_id}&bar={src_bar}&limit=300"
        if after_ts:
            q += f"&after={after_ts}"
        page_data = []
        for base in [OKX_PUBLIC_URL, "https://www.okx.com", "https://aws.okx.com"]:
            base_clean = base.strip().rstrip("/")
            if not base_clean:
                continue
            res = _http_get_json_sync(f"{base_clean}{q}")
            if res.get("code") == "0" and res.get("data"):
                page_data = res["data"]
                break
        if not page_data:
            break
        collected.extend(page_data)
        after_ts = str(page_data[-1][0])
        if len(collected) >= total_needed:
            break
    return collected[:total_needed]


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
        inst_id = (qs.get("instId", [""])[0] or "").strip()
        orig_limit = int(qs.get("limit", ["240"])[0] or "240")
        need_raw = min(900, max(300, orig_limit * factor + factor))
        raw_list = _fetch_paginated_raw_candles(inst_id, src_bar, need_raw)
        if raw_list:
            agg_data = _aggregate_okx_candles(raw_list, factor)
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
# MATEMATICKA KNIZNICA PRE INDIKATORY (HA, EMA, TILLSON T3, PSAR, ADX)
# ==============================================================================

def _calc_ema_series(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    length = max(1, int(length))
    alpha = 2.0 / (length + 1.0)
    ema = [values[0]]
    for val in values[1:]:
        ema.append(val * alpha + ema[-1] * (1.0 - alpha))
    return ema


def _calc_tillson_t3_series(values: list[float], length: int, vfactor: float = 0.7) -> list[float]:
    if not values:
        return []
    length = max(1, int(length))
    e1 = _calc_ema_series(values, length)
    e2 = _calc_ema_series(e1, length)
    e3 = _calc_ema_series(e2, length)
    e4 = _calc_ema_series(e3, length)
    e5 = _calc_ema_series(e4, length)
    e6 = _calc_ema_series(e5, length)

    c1 = -(vfactor ** 3)
    c2 = 3.0 * (vfactor ** 2) + 3.0 * (vfactor ** 3)
    c3 = -6.0 * (vfactor ** 2) - 3.0 * vfactor - 3.0 * (vfactor ** 3)
    c4 = 1.0 + 3.0 * vfactor + (vfactor ** 3) + 3.0 * (vfactor ** 2)

    return [c1 * e6[i] + c2 * e5[i] + c3 * e4[i] + c4 * e3[i] for i in range(len(values))]


def _compute_heikin_ashi_ohlc(opens: list[float], highs: list[float], lows: list[float], closes: list[float]) -> tuple[list[float], list[float], list[float], list[float]]:
    n = len(closes)
    ha_o, ha_h, ha_l, ha_c = [], [], [], []
    for i in range(n):
        c = (opens[i] + highs[i] + lows[i] + closes[i]) / 4.0
        o = (opens[i] + closes[i]) / 2.0 if i == 0 else (ha_o[-1] + ha_c[-1]) / 2.0
        h = max(highs[i], o, c)
        l = min(lows[i], o, c)
        ha_o.append(o)
        ha_h.append(h)
        ha_l.append(l)
        ha_c.append(c)
    return ha_o, ha_h, ha_l, ha_c


def _calc_psar_series(highs: list[float], lows: list[float], closes: list[float], start: float = 0.025, inc: float = 0.025, max_af: float = 0.20) -> tuple[list[float], list[bool]]:
    n = len(closes)
    if n < 2:
        return [closes[0]] if n == 1 else [], [True] if n == 1 else []

    sar = [0.0] * n
    is_bull = [True] * n

    bull = closes[1] >= closes[0]
    af = start
    ep = highs[0] if bull else lows[0]
    sar[0] = lows[0] if bull else highs[0]
    is_bull[0] = bull

    for i in range(1, n):
        prev_sar = sar[i - 1]
        curr_sar = prev_sar + af * (ep - prev_sar)

        if bull:
            if i >= 2:
                curr_sar = min(curr_sar, lows[i - 1], lows[i - 2])
            else:
                curr_sar = min(curr_sar, lows[i - 1])

            if lows[i] < curr_sar:
                bull = False
                curr_sar = max(ep, highs[i])
                ep = lows[i]
                af = start
            else:
                if highs[i] > ep:
                    ep = highs[i]
                    af = min(af + inc, max_af)
        else:
            if i >= 2:
                curr_sar = max(curr_sar, highs[i - 1], highs[i - 2])
            else:
                curr_sar = max(curr_sar, highs[i - 1])

            if highs[i] > curr_sar:
                bull = True
                curr_sar = min(ep, lows[i])
                ep = highs[i]
                af = start
            else:
                if lows[i] < ep:
                    ep = lows[i]
                    af = min(af + inc, max_af)

        sar[i] = curr_sar
        is_bull[i] = bull

    return sar, is_bull


def _calc_adx(highs: list[float], lows: list[float], closes: list[float], length: int = 14) -> float:
    n = len(closes)
    if n < length * 2 + 2:
        return 0.0

    tr_list, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        h_diff = highs[i] - highs[i - 1]
        l_diff = lows[i - 1] - lows[i]
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        tr_list.append(tr)
        plus_dm.append(h_diff if (h_diff > l_diff and h_diff > 0.0) else 0.0)
        minus_dm.append(l_diff if (l_diff > h_diff and l_diff > 0.0) else 0.0)

    atr_smooth = sum(tr_list[:length]) / length
    plus_smooth = sum(plus_dm[:length]) / length
    minus_smooth = sum(minus_dm[:length]) / length

    dx_list = []
    for i in range(length, len(tr_list)):
        atr_smooth = (atr_smooth * (length - 1) + tr_list[i]) / length
        plus_smooth = (plus_smooth * (length - 1) + plus_dm[i]) / length
        minus_smooth = (minus_smooth * (length - 1) + minus_dm[i]) / length

        if atr_smooth > 0:
            p_di = 100.0 * (plus_smooth / atr_smooth)
            m_di = 100.0 * (minus_smooth / atr_smooth)
            di_sum = p_di + m_di
            dx = (100.0 * abs(p_di - m_di) / di_sum) if di_sum > 0 else 0.0
        else:
            dx = 0.0
        dx_list.append(dx)

    if len(dx_list) < length:
        return dx_list[-1] if dx_list else 0.0

    adx = sum(dx_list[:length]) / length
    for dx_val in dx_list[length:]:
        adx = (adx * (length - 1) + dx_val) / length

    return adx


# ==============================================================================
# STRATEGIA: SMART WINDOW SAR + T3 + EMA + ADX + TP / BE / SL (LONG)
# ==============================================================================

def evaluate_strategy_sync(symbol: str, bar_tf: str = "8m", exit_only_for_active: bool = False) -> dict:
    global MARKET_SCANNER_CACHE
    coin_key = symbol.split("-")[0]

    try:
        ema_len = max(5, min(300, int(SETTINGS.get("ema_len", 200))))
        need_candles = max(110, min(260, ema_len + 30))
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit={need_candles}")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 30:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol,
                "price": 0.0,
                "signal_note": "NO_TELEMETRY",
                "status_color": "muted",
                "exec_signal": "STANDBY",
                "signal": "NO_DATA",
            }
            return {"buy": False, "sell": False, "sell_reason": "", "block_reason": "", "signal_note": "NO_DATA"}

        candles = list(reversed(res["data"]))
        closed_candles = candles[:-1]
        live_candle = candles[-1]
        current_price = safe_float(live_candle[4], 0.0)

        opens = [safe_float(c[1]) for c in closed_candles]
        highs = [safe_float(c[2]) for c in closed_candles]
        lows = [safe_float(c[3]) for c in closed_candles]
        closes = [safe_float(c[4]) for c in closed_candles]

        # 1. Volitelny EMA filter
        use_ema = bool(SETTINGS.get("use_ema_filter", False))
        ema_val = _calc_ema_series(closes, ema_len)[-1] if use_ema else 0.0
        ema_long_ok = (closes[-1] > ema_val) if use_ema else True

        # 2. Volitelny ADX filter
        use_adx = bool(SETTINGS.get("use_adx_filter", True))
        adx_min = safe_float(SETTINGS.get("adx_min"), 20.0)
        adx_val = _calc_adx(highs, lows, closes, 14) if use_adx else 99.0
        adx_ok = (adx_val >= adx_min) if use_adx else True

        # 3. Heikin-Ashi alebo klasicke sviecky pre PSAR a T3
        use_ha = bool(SETTINGS.get("use_ha_indicators", True))
        if use_ha:
            _, ind_h, ind_l, ind_c = _compute_heikin_ashi_ohlc(opens, highs, lows, closes)
        else:
            ind_h, ind_l, ind_c = highs, lows, closes

        sar_start = max(0.005, safe_float(SETTINGS.get("sar_start"), 0.025))
        sar_inc = max(0.005, safe_float(SETTINGS.get("sar_inc"), 0.025))
        sar_max = max(0.05, safe_float(SETTINGS.get("sar_max"), 0.200))

        _, sar_bull_flags = _calc_psar_series(ind_h, ind_l, ind_c, start=sar_start, inc=sar_inc, max_af=sar_max)
        sar_is_bull = sar_bull_flags[-1]
        sar_turn_bear = (not sar_is_bull) and sar_bull_flags[-2]

        # Chytré okno vstupu: zisti, pred kolkymi svieckami sa SAR preklopil na modry
        entry_window = max(1, min(6, int(SETTINGS.get("sar_entry_window", 3))))
        bars_since_sar_flip = 999
        if sar_is_bull:
            count = 0
            for flag in reversed(sar_bull_flags):
                if flag:
                    count += 1
                else:
                    break
            bars_since_sar_flip = count  # 1 = prave teraz sa preklopil, 2 = 1 sviecku dozadu, atd.

        sar_window_ok = sar_is_bull and (bars_since_sar_flip <= entry_window)

        # 4. Volitelny Tillson T3 filter
        use_t3 = bool(SETTINGS.get("use_t3_filter", True))
        t3_fast_len = max(1, int(SETTINGS.get("t3_fast_len", 8)))
        t3_slow_len = max(2, int(SETTINGS.get("t3_slow_len", 13)))
        if use_t3:
            t3_fast = _calc_tillson_t3_series(ind_c, t3_fast_len, 0.7)
            t3_slow = _calc_tillson_t3_series(ind_c, t3_slow_len, 0.7)
            t3_long_ok = (t3_fast[-1] > t3_slow[-1]) and (ind_c[-1] > t3_fast[-1])
        else:
            t3_long_ok = True

        is_in_trade = coin_key in ACTIVE_TRADES
        buy_signal = False
        sell_signal = False
        sell_reason = ""
        block_reason = ""

        # --- KONTROLA VYSTUPU (TP / BE / SL / SAR EXIT) ---
        if is_in_trade:
            trade = ACTIVE_TRADES[coin_key]
            entry_p = safe_float(trade.get("entry_price"), current_price)
            highest_p = max(safe_float(trade.get("highest_price"), entry_p), current_price)
            trade["highest_price"] = highest_p

            gross_pct = ((current_price - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
            max_gross_pct = ((highest_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0

            if bool(SETTINGS.get("use_be", True)):
                be_trig = safe_float(SETTINGS.get("be_trigger_pct"), 0.70)
                be_off = safe_float(SETTINGS.get("be_offset_pct"), 0.25)
                if not trade.get("be_active", False) and max_gross_pct >= be_trig:
                    trade["be_active"] = True
                    trade["be_stop_price"] = round(entry_p * (1.0 + be_off / 100.0), 6)
                    log_event(f"SHIELD LOCK [BE] aktivovany pre {symbol} @ {trade['be_stop_price']:.4f} (+{be_off:.2f}%)", persist=True)

            if bool(SETTINGS.get("use_tp", True)):
                tp_pct = safe_float(SETTINGS.get("tp_pct"), 1.10)
                if gross_pct >= tp_pct:
                    sell_signal = True
                    sell_reason = f"TARGET HIT (+{gross_pct:.2f}%)"

            if not sell_signal and trade.get("be_active", False):
                be_stop = safe_float(trade.get("be_stop_price"), 0.0)
                if be_stop > 0 and current_price <= be_stop:
                    sell_signal = True
                    sell_reason = f"SHIELD EXIT [BE] ({gross_pct:+.2f}%)"

            if not sell_signal and bool(SETTINGS.get("use_sl", True)):
                sl_pct = abs(safe_float(SETTINGS.get("sl_pct"), 1.50))
                if gross_pct <= -sl_pct:
                    sell_signal = True
                    sell_reason = f"STOP LOSS ({gross_pct:.2f}%)"

            if not sell_signal and bool(SETTINGS.get("use_sar_exit", True)) and sar_turn_bear:
                sell_signal = True
                sell_reason = f"SAR REVERSAL ({gross_pct:+.2f}%)"

        # --- KONTROLA VSTUPU (NAKUPU) ---
        if not is_in_trade and not exit_only_for_active:
            if sar_window_ok:
                if use_ema and not ema_long_ok:
                    block_reason = f"SUB-EMA{ema_len}"
                elif use_t3 and not t3_long_ok:
                    block_reason = f"T3_WAIT (BAR {bars_since_sar_flip}/{entry_window})"
                elif use_adx and not adx_ok:
                    block_reason = f"LOW_ADX ({adx_val:.1f}<{adx_min:.0f})"
                else:
                    buy_signal = True

        parts = [f"SAR:{'BLUE[' + str(bars_since_sar_flip) + ']' if sar_is_bull else 'RED'}"]
        if use_t3:
            parts.append(f"T3:{'LOCKED' if t3_long_ok else 'OFF'}")
        if use_ema:
            parts.append(f"EMA{ema_len}:{'ABOVE' if ema_long_ok else 'BELOW'}")
        if use_adx:
            parts.append(f"ADX:{adx_val:.1f}")
        signal_note = " // ".join(parts)

        if is_in_trade:
            be_tag = " [SHIELD]" if ACTIVE_TRADES[coin_key].get("be_active") else ""
            exec_sig = f"EXITING ({sell_reason})" if sell_signal else f"ENGAGED{be_tag}"
            status_color = "red" if sell_signal else "cyan"
            sig_code = "SELL" if sell_signal else "HOLD"
        elif buy_signal:
            exec_sig = "EXECUTE BUY"
            status_color = "green"
            sig_code = "BUY"
        elif block_reason:
            exec_sig = f"HOLD [{block_reason}]"
            status_color = "yellow"
            sig_code = "BLOK"
        else:
            exec_sig = "SCANNING"
            status_color = "muted"
            sig_code = "WAIT"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(current_price, 6),
            "signal_note": signal_note,
            "status_color": status_color,
            "exec_signal": exec_sig,
            "signal": sig_code,
        }

        return {
            "buy": False if exit_only_for_active else buy_signal,
            "sell": sell_signal,
            "sell_reason": sell_reason or "Strategia SELL signal",
            "block_reason": block_reason,
            "signal_note": signal_note,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "block_reason": "", "signal_note": "ERR"}


async def evaluate_strategy(symbol: str, bar_tf: str = "8m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_strategy_sync, symbol, bar_tf, exit_only_for_active)


# ==============================================================================
# VYKONAVANIE OBCHODOV (EXEKUCIA NAKUPU A PREDAJA NA OKX)
# ==============================================================================

async def execute_autonomous_buy(okx_symbol: str, source: str = "AUTO"):
    global ACTIVE_TRADES, LAST_TRADE_TIME
    async with trade_lock:
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0]
        now_ts = time.time()
        max_allowed = int(SETTINGS.get("max_parallel", 1))

        if coin_name in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_allowed:
            return

        LAST_TRADE_TIME[coin_name] = now_ts
        free_capital = await fetch_account_capital("USDC")
        budget_cap = safe_float(SETTINGS.get("max_budget_cap"), 1000.0)
        allocated_capital_base = free_capital / max(1, max_allowed)

        if SETTINGS.get("compounding_enabled", False):
            safe_budget = allocated_capital_base * 0.98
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

        raw_amount = safe_budget / current_price
        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
        if not formatted_sz:
            log_event(f"Mnozstvo pre {okx_symbol} nedosahuje minimum burzy minSz ({min_sz})")
            return

        order_body = json.dumps({
            "instId": okx_symbol,
            "tdMode": "cash",
            "side": "buy",
            "ordType": "market",
            "sz": formatted_sz,
        })
        order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
        if order_res.get("code") != "0":
            err_msg = order_res.get("msg", "Neznama chyba OKX")
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
            log_event(f"Par {okx_symbol} odmietnuty ({err_msg}) - pauza {int(DEMO_REJECTED_COOLDOWN_SEC // 60)} min.")
            return

        coin_amount = float(formatted_sz)
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

        tp_pct = safe_float(SETTINGS.get("tp_pct"), 1.10)
        sl_pct = abs(safe_float(SETTINGS.get("sl_pct"), 1.50))
        tp_price = round(current_price * (1.0 + tp_pct / 100.0), 6) if SETTINGS.get("use_tp") else 0.0
        sl_price = round(current_price * (1.0 - sl_pct / 100.0), 6) if SETTINGS.get("use_sl") else 0.0

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "tp_price": tp_price,
            "sl_price": sl_price,
            "be_active": False,
            "be_stop_price": 0.0,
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
            "source": source,
        }
        save_persistent_data()

        log_event(
            f"NAKUP [{source}] [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f} | "
            f"TP: {tp_price:.4f} | SL: {sl_price:.4f} | Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}",
            persist=True,
        )
        send_telegram_msg(
            f"<b>[HUD DEPLOY · {source} · {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>SECTOR:</b> {okx_symbol}\n"
            f"<b>ENTRY:</b> {current_price:.4f}\n"
            f"<b>TP / SL:</b> {tp_price:.4f} / {sl_price:.4f}\n"
            f"<b>ALLOCATION:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}"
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
                "instId": symbol,
                "tdMode": "cash",
                "side": "sell",
                "ordType": "market",
                "sz": fmt_sz,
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
                f"{result_square} <b>[HUD POSITION CLOSED · {reason}]</b>\n"
                f"<b>SECTOR:</b> {symbol}\n"
                f"<b>NET PNL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)"
            )
        except Exception as e:
            log_event(f"Chyba pri zatvarani {symbol}: {e}")
        finally:
            if sell_ok and coin in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin]
                save_persistent_data()


# ==============================================================================
# SLUCKY NA POZADIE (MONITOR POZICII + AUTONOMNY SKENER)
# ==============================================================================

async def positions_exit_monitor_loop():
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(3)
    while True:
        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                CURRENT_STAGE = f"SYS.STATUS // CORE ONLINE [{CURRENT_TIMEFRAME} · SLOTS {SETTINGS.get('max_parallel', 4)}x] · SCANNING SECTORS..."
            else:
                CURRENT_STAGE = "SYS.STATUS // REACTOR STANDBY (PAUSED)."
            await asyncio.sleep(4)
            continue

        try:
            tf_str = CURRENT_TIMEFRAME.lower()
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

                sig = await evaluate_strategy(symbol, bar_tf=tf_str, exit_only_for_active=True)
                if sig.get("sell", False):
                    sell_rsn = sig.get("sell_reason") or "Strategia SELL signal"
                    log_event(f"SIGNAL PREDAJA [{symbol}]: {sell_rsn} -> odosielam predaj.")
                    await close_trade_position(coin, sell_rsn)
                    continue

                CURRENT_STAGE = f"SYS.STATUS // ENGAGED SLOTS: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%)"
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(4)


async def autonomous_scanner_loop():
    await asyncio.sleep(3)
    log_event(f"Autonomny skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov (SMART SAR+T3 HUD).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 1))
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

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 120)):
                    continue

                if sig.get("buy", False):
                    await execute_autonomous_buy(symbol, source="AUTO")
                elif sig.get("block_reason"):
                    log_block_throttled(symbol, sig["block_reason"], cooldown_sec=180.0)

                await asyncio.sleep(0.25)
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
    load_persistent_data()
    if ACTIVE_TRADES:
        log_event(f"Obnovenych {len(ACTIVE_TRADES)} otvorenych pozicii z pamate: {', '.join(ACTIVE_TRADES.keys())}", persist=True)
    await update_top_liquid_symbols()
    log_event(f"APEX SCI-FI HUD ({len(TOP_LIQUID_SYMBOLS)} symbolov) spusteny | Stav: {STATE_FILE}", persist=True)
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX SCI-FI HUD ({len(TOP_LIQUID_SYMBOLS)} symbolov) ONLINE!")
    try:
        yield
    finally:
        save_persistent_data()
        for task in (monitor_task, scanner_task, updater_task):
            task.cancel()
        await asyncio.gather(monitor_task, scanner_task, updater_task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


# ==============================================================================
# API ENDPOINTY PRE OVLADANIE Z DASHBOARDU A TELEGRAMU
# ==============================================================================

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
    status_str = "ONLINE" if IS_BOT_ACTIVE else "STANDBY"
    CURRENT_STAGE = f"SYS.STATUS // REACTOR {status_str}."
    log_event(f"Prepinal bota: {status_str}", persist=True)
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
    try:
        p = await request.json()
        SETTINGS["reentry_cooldown_sec"] = max(0, min(86400, int(p.get("reentry_cooldown_sec", SETTINGS["reentry_cooldown_sec"]))))
        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))

        SETTINGS["use_ha_indicators"] = bool(p.get("use_ha_indicators", SETTINGS["use_ha_indicators"]))
        SETTINGS["sar_start"] = max(0.005, min(0.5, float(p.get("sar_start", SETTINGS["sar_start"]))))
        SETTINGS["sar_inc"] = max(0.005, min(0.5, float(p.get("sar_inc", SETTINGS["sar_inc"]))))
        SETTINGS["sar_max"] = max(0.05, min(1.0, float(p.get("sar_max", SETTINGS["sar_max"]))))
        SETTINGS["sar_entry_window"] = max(1, min(6, int(p.get("sar_entry_window", SETTINGS["sar_entry_window"]))))

        SETTINGS["use_ema_filter"] = bool(p.get("use_ema_filter", SETTINGS["use_ema_filter"]))
        SETTINGS["ema_len"] = max(5, min(300, int(p.get("ema_len", SETTINGS["ema_len"]))))

        SETTINGS["use_t3_filter"] = bool(p.get("use_t3_filter", SETTINGS["use_t3_filter"]))
        SETTINGS["t3_fast_len"] = max(1, min(100, int(p.get("t3_fast_len", SETTINGS["t3_fast_len"]))))
        SETTINGS["t3_slow_len"] = max(2, min(200, int(p.get("t3_slow_len", SETTINGS["t3_slow_len"]))))

        SETTINGS["use_adx_filter"] = bool(p.get("use_adx_filter", SETTINGS["use_adx_filter"]))
        SETTINGS["adx_min"] = max(5.0, min(60.0, float(p.get("adx_min", SETTINGS["adx_min"]))))
        SETTINGS["use_sar_exit"] = bool(p.get("use_sar_exit", SETTINGS["use_sar_exit"]))

        SETTINGS["use_tp"] = bool(p.get("use_tp", SETTINGS["use_tp"]))
        SETTINGS["tp_pct"] = max(0.1, min(50.0, float(p.get("tp_pct", SETTINGS["tp_pct"]))))

        SETTINGS["use_sl"] = bool(p.get("use_sl", SETTINGS["use_sl"]))
        SETTINGS["sl_pct"] = max(0.1, min(50.0, float(p.get("sl_pct", SETTINGS["sl_pct"]))))

        SETTINGS["use_be"] = bool(p.get("use_be", SETTINGS["use_be"]))
        SETTINGS["be_trigger_pct"] = max(0.05, min(20.0, float(p.get("be_trigger_pct", SETTINGS["be_trigger_pct"]))))
        SETTINGS["be_offset_pct"] = max(-2.0, min(10.0, float(p.get("be_offset_pct", SETTINGS["be_offset_pct"]))))

        save_persistent_data()
        log_event("Konfiguracia reaktora a strategie aktualizovana.", persist=True)
        return JSONResponse({"status": "success", "settings": SETTINGS})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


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
    log_event("Systemove logy precistene.", persist=True)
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
    if len(ACTIVE_TRADES) >= int(SETTINGS.get("max_parallel", 1)):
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
        await close_trade_position(coin, "Emergency Jettison (All)")
        sold.append(symbol)
    return JSONResponse({"status": "success", "sold": sold})


HTML_TEMPLATE_CONTENT = r"""<!DOCTYPE html>
<html lang="sk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>A.P.E.X. // QUANTUM TACTICAL HUD v4.2</title>
    <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700;800;900&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-space: #03060c;
            --bg-hud: rgba(6, 14, 28, 0.86);
            --bg-cell: rgba(3, 9, 20, 0.92);
            --neon-cyan: #00f3ff;
            --neon-cyan-dim: rgba(0, 243, 255, 0.14);
            --neon-cyan-border: rgba(0, 243, 255, 0.35);
            --neon-green: #00ff9d;
            --neon-green-dim: rgba(0, 255, 157, 0.14);
            --neon-crimson: #ff2a6d;
            --neon-crimson-dim: rgba(255, 42, 109, 0.16);
            --neon-amber: #ffb703;
            --neon-amber-dim: rgba(255, 183, 3, 0.15);
            --neon-purple: #b5179e;
            --text-main: #e2f1ff;
            --text-dim: #7a9ec2;
            --text-muted: #456280;
            --font-hud: "Orbitron", sans-serif;
            --font-mono: "JetBrains Mono", monospace;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html, body {
            background-color: var(--bg-space);
            background-image:
                radial-gradient(circle at 50% 0%, rgba(0, 243, 255, 0.08) 0%, transparent 55%),
                linear-gradient(rgba(0, 243, 255, 0.03) 1px, transparent 1px),
                linear-gradient(90deg, rgba(0, 243, 255, 0.03) 1px, transparent 1px);
            background-size: 100% 100%, 32px 32px, 32px 32px;
            color: var(--text-main);
            font-family: var(--font-mono);
            min-height: 100vh;
            padding: 16px 20px 44px;
            overflow-x: hidden;
        }
        /* Jemny CRT / HUD scanline overlay */
        body::after {
            content: "";
            position: fixed;
            inset: 0;
            background: repeating-linear-gradient(
                0deg,
                rgba(0, 0, 0, 0.12) 0px,
                rgba(0, 0, 0, 0.12) 1px,
                transparent 1px,
                transparent 3px
            );
            pointer-events: none;
            z-index: 9999;
        }
        .container { max-width: 1400px; width: 100%; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }

        /* Zrezane Sci-Fi HUD panely */
        .hud-frame {
            background: var(--bg-hud);
            border: 1px solid var(--neon-cyan-border);
            box-shadow: 0 0 18px rgba(0, 243, 255, 0.06), inset 0 0 20px rgba(0, 243, 255, 0.03);
            clip-path: polygon(0 12px, 12px 0, calc(100% - 12px) 0, 100% 12px, 100% calc(100% - 12px), calc(100% - 12px) 100%, 12px 100%, 0 calc(100% - 12px));
            position: relative;
        }
        .hud-header { padding: 16px 20px; display: flex; flex-direction: column; gap: 12px; }
        .header-top { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 14px; }

        .brand-wrap { display: flex; flex-direction: column; gap: 6px; }
        .brand-title-row { display: flex; align-items: center; gap: 10px; }
        .reactor-dot {
            width: 10px; height: 10px; border-radius: 50%;
            background: var(--neon-green);
            box-shadow: 0 0 10px var(--neon-green), 0 0 20px var(--neon-green);
            animation: pulseCore 1.8s infinite ease-in-out;
        }
        .reactor-dot.paused {
            background: var(--neon-crimson);
            box-shadow: 0 0 10px var(--neon-crimson);
            animation: none;
        }
        @keyframes pulseCore {
            0%, 100% { opacity: 1; transform: scale(1); }
            50% { opacity: 0.45; transform: scale(0.8); }
        }
        .brand h1 {
            font-family: var(--font-hud);
            font-size: 1.15rem;
            font-weight: 900;
            letter-spacing: 0.12em;
            color: var(--neon-cyan);
            text-shadow: 0 0 12px rgba(0, 243, 255, 0.45);
        }
        .telemetry-strip { display: flex; flex-wrap: wrap; gap: 8px 18px; font-size: 0.72rem; color: var(--text-dim); }
        .telemetry-strip span b { font-family: var(--font-hud); letter-spacing: 0.05em; }
        .val-amber { color: var(--neon-amber); text-shadow: 0 0 8px rgba(255, 183, 3, 0.35); }
        .val-cyan { color: var(--neon-cyan); text-shadow: 0 0 8px rgba(0, 243, 255, 0.35); }

        .header-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
        .hud-btn {
            background: var(--bg-cell);
            border: 1px solid var(--neon-cyan-border);
            color: var(--text-main);
            padding: 6px 12px;
            font-size: 0.68rem;
            font-weight: 700;
            font-family: var(--font-hud);
            letter-spacing: 0.06em;
            cursor: pointer;
            clip-path: polygon(6px 0, 100% 0, 100% calc(100% - 6px), calc(100% - 6px) 100%, 0 100%, 0 6px);
            transition: all 0.15s ease;
            text-transform: uppercase;
        }
        .hud-btn:hover {
            border-color: var(--neon-cyan);
            background: var(--neon-cyan-dim);
            box-shadow: 0 0 12px rgba(0, 243, 255, 0.28);
            color: #fff;
        }
        .btn-online {
            border-color: var(--neon-green);
            color: var(--neon-green);
            background: var(--neon-green-dim);
            box-shadow: 0 0 10px rgba(0, 255, 157, 0.2);
        }
        .btn-offline {
            border-color: var(--text-muted);
            color: var(--text-muted);
        }
        .btn-engaged {
            border-color: var(--neon-cyan) !important;
            color: #020813 !important;
            background: var(--neon-cyan) !important;
            box-shadow: 0 0 14px rgba(0, 243, 255, 0.55) !important;
            font-weight: 900 !important;
        }
        .btn-danger {
            background: var(--neon-crimson-dim);
            color: var(--neon-crimson);
            border-color: var(--neon-crimson);
        }
        .btn-danger:hover:not(:disabled) {
            background: var(--neon-crimson);
            color: #fff;
            box-shadow: 0 0 15px rgba(255, 42, 109, 0.6);
        }
        .btn-danger:disabled { opacity: 0.28; cursor: not-allowed; }
        .btn-sm { padding: 4px 9px; font-size: 0.63rem; }

        .target-lock-box {
            display: inline-flex; align-items: center; gap: 4px;
            border: 1px solid var(--neon-cyan-border);
            padding: 2px 4px 2px 10px;
            background: var(--bg-cell);
            clip-path: polygon(6px 0, 100% 0, 100% calc(100% - 6px), calc(100% - 6px) 100%, 0 100%, 0 6px);
        }
        .target-input {
            background: transparent; border: none; color: var(--neon-cyan);
            font-family: var(--font-hud); font-size: 0.68rem; width: 64px; outline: none; text-transform: uppercase;
        }

        .control-ribbon {
            display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
            padding-top: 10px; border-top: 1px solid rgba(0, 243, 255, 0.14);
        }
        .ribbon-group { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
        .ribbon-label {
            font-family: var(--font-hud); font-size: 0.6rem; font-weight: 700;
            color: var(--neon-cyan); letter-spacing: 0.08em; margin-right: 4px;
        }

        .telemetry-banner {
            padding: 10px 16px; display: flex; align-items: center; justify-content: space-between;
            gap: 12px; flex-wrap: wrap; font-size: 0.72rem;
            border-left: 3px solid var(--neon-cyan);
        }

        /* 4 KPI Karty */
        .kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
        .kpi-card { padding: 14px 18px; position: relative; }
        .kpi-card::before {
            content: ""; position: absolute; top: 0; left: 16px; right: 16px; height: 2px;
            background: linear-gradient(90deg, transparent, var(--neon-cyan), transparent);
            opacity: 0.6;
        }
        .kpi-title { font-family: var(--font-hud); font-size: 0.62rem; letter-spacing: 0.1em; color: var(--text-dim); text-transform: uppercase; }
        .kpi-val { font-family: var(--font-hud); font-size: 1.35rem; font-weight: 800; color: #fff; margin-top: 6px; letter-spacing: 0.04em; }
        .kpi-sub { font-size: 0.65rem; color: var(--text-muted); margin-top: 4px; }

        /* Konfiguracny panel */
        .config-deck { padding: 14px 18px; display: flex; flex-direction: column; gap: 12px; }
        .config-row { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
        .config-sep { border-top: 1px dashed rgba(0, 243, 255, 0.18); padding-top: 10px; }
        .deck-tag {
            font-family: var(--font-hud); font-size: 0.63rem; font-weight: 800;
            color: var(--neon-amber); letter-spacing: 0.08em; text-transform: uppercase;
        }
        .deck-fields { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; font-size: 0.71rem; color: var(--text-dim); }
        .deck-field { display: flex; align-items: center; gap: 6px; }
        .hud-input {
            background: #020712; border: 1px solid var(--neon-cyan-border); color: var(--neon-cyan);
            font-family: var(--font-mono); font-weight: 700; padding: 4px 6px; font-size: 0.69rem; width: 62px; text-align: right;
        }
        .hud-input:focus { outline: none; border-color: var(--neon-amber); color: var(--neon-amber); }
        .hud-check { width: 14px; height: 14px; accent-color: var(--neon-cyan); cursor: pointer; }

        /* Sekcie a Tabulky */
        .sec-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; padding: 0 4px; }
        .sec-title {
            font-family: var(--font-hud); font-size: 0.72rem; font-weight: 700;
            letter-spacing: 0.12em; color: var(--neon-cyan); text-transform: uppercase;
        }
        .table-wrap { max-height: 290px; overflow-y: auto; }
        table { width: 100%; border-collapse: collapse; text-align: left; font-size: 0.71rem; }
        th {
            font-family: var(--font-hud); color: var(--text-dim); padding: 10px 12px;
            border-bottom: 1px solid var(--neon-cyan-border); font-size: 0.6rem; letter-spacing: 0.08em;
            background: rgba(4, 11, 24, 0.96); position: sticky; top: 0; z-index: 2;
        }
        td { padding: 9px 12px; border-bottom: 1px solid rgba(0, 243, 255, 0.07); }

        .tag { display: inline-block; padding: 2px 8px; font-family: var(--font-hud); font-size: 0.6rem; font-weight: 700; letter-spacing: 0.06em; }
        .tag-green { background: var(--neon-green-dim); color: var(--neon-green); border: 1px solid var(--neon-green); box-shadow: 0 0 8px rgba(0, 255, 157, 0.2); }
        .tag-red { background: var(--neon-crimson-dim); color: var(--neon-crimson); border: 1px solid var(--neon-crimson); }
        .tag-yellow { background: var(--neon-amber-dim); color: var(--neon-amber); border: 1px solid var(--neon-amber); }
        .tag-cyan { background: var(--neon-cyan-dim); color: var(--neon-cyan); border: 1px solid var(--neon-cyan); }
        .tag-muted { background: rgba(69, 98, 128, 0.15); color: var(--text-dim); border: 1px solid rgba(69, 98, 128, 0.35); }

        .row-green { background: rgba(0, 255, 157, 0.06); }
        .row-red { background: rgba(255, 42, 109, 0.06); }
        .row-yellow { background: rgba(255, 183, 3, 0.05); }
        .row-cyan { background: rgba(0, 243, 255, 0.06); }

        .c-green { color: var(--neon-green); font-weight: 700; text-shadow: 0 0 8px rgba(0, 255, 157, 0.3); }
        .c-red { color: var(--neon-crimson); font-weight: 700; text-shadow: 0 0 8px rgba(255, 42, 109, 0.3); }
        .c-amber { color: var(--neon-amber); font-weight: 700; }
        .c-muted { color: var(--text-muted); }

        /* Progress bar pre TP / SL */
        .bar-track { width: 110px; height: 5px; background: rgba(255,255,255,0.08); margin-top: 4px; position: relative; overflow: hidden; }
        .bar-fill-pos { height: 100%; background: var(--neon-green); box-shadow: 0 0 6px var(--neon-green); }
        .bar-fill-neg { height: 100%; background: var(--neon-crimson); box-shadow: 0 0 6px var(--neon-crimson); }

        .terminal-logs {
            padding: 12px 16px; height: 220px; overflow-y: auto; font-size: 0.69rem;
            color: var(--text-dim); display: flex; flex-direction: column; gap: 4px;
            background: rgba(2, 6, 14, 0.94);
        }
        .log-line::before { content: "> "; color: var(--neon-cyan); }

        .toast-stack { position: fixed; right: 20px; bottom: 20px; display: flex; flex-direction: column; gap: 8px; z-index: 1000; }
        .hud-toast {
            background: #051124; border: 1px solid var(--neon-cyan); color: var(--neon-cyan);
            font-family: var(--font-hud); font-size: 0.66rem; letter-spacing: 0.06em; padding: 10px 14px;
            box-shadow: 0 0 16px rgba(0, 243, 255, 0.3);
        }
        @media (max-width: 1000px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 600px) { .kpi-grid { grid-template-columns: 1fr; } }
    </style>
</head>
<body>
    <div class="container">
        <!-- HLAVNY VELITELSKY MOSTIK -->
        <header class="hud-frame hud-header">
            <div class="header-top">
                <div class="brand-wrap">
                    <div class="brand-title-row">
                        <div id="reactor-led" class="reactor-dot {% if not IS_BOT_ACTIVE %}paused{% endif %}"></div>
                        <div class="brand"><h1>A.P.E.X. // QUANTUM TACTICAL HUD</h1></div>
                    </div>
                    <div class="telemetry-strip">
                        <span>RESERVE: <b id="header-balance" class="val-amber">-- USDC</b></span>
                        <span>TIMEFRAME: <b id="header-tf" class="val-amber">{{ CURRENT_TIMEFRAME }}</b></span>
                        <span>ACTIVE SLOTS: <b id="header-parallel" class="val-cyan">{{ SETTINGS.max_parallel }}X</b></span>
                        <span>MAX ALLOC: <b id="header-budget" class="val-cyan">{{ SETTINGS.max_budget_cap|int }} USDC</b></span>
                    </div>
                </div>
                <div class="header-actions">
                    <div class="target-lock-box">
                        <input type="text" id="custom-coin" class="target-input" placeholder="SOL">
                        <button class="hud-btn btn-online btn-sm" onclick="manualBuyCustom()">DEPLOY</button>
                    </div>
                    <button id="compounding-btn" class="hud-btn {% if SETTINGS.compounding_enabled %}btn-engaged{% endif %}" onclick="toggleCompounding()">COMPOUND: {% if SETTINGS.compounding_enabled %}ON{% else %}OFF{% endif %}</button>
                    <button id="bot-btn" class="hud-btn {% if IS_BOT_ACTIVE %}btn-online{% else %}btn-offline{% endif %}" onclick="toggleBot()">{% if IS_BOT_ACTIVE %}CORE: ONLINE{% else %}CORE: PAUSED{% endif %}</button>
                    <button id="sell-btn" class="hud-btn btn-danger" onclick="sellNow()" disabled>JETTISON ALL</button>
                </div>
            </div>

            <div class="control-ribbon">
                <div class="ribbon-group">
                    <span class="ribbon-label">SCAN TF //</span>
                    <button class="tf-btn hud-btn btn-sm" data-tf="3M" onclick="setTf('3m')">3M</button>
                    <button class="tf-btn hud-btn btn-sm" data-tf="5M" onclick="setTf('5m')">5M</button>
                    <button class="tf-btn hud-btn btn-sm" data-tf="8M" onclick="setTf('8m')">8M</button>
                    <button class="tf-btn hud-btn btn-sm" data-tf="15M" onclick="setTf('15m')">15M</button>
                    <button class="tf-btn hud-btn btn-sm" data-tf="30M" onclick="setTf('30m')">30M</button>
                    <button class="tf-btn hud-btn btn-sm" data-tf="1H" onclick="setTf('1h')">1H</button>
                    <button class="tf-btn hud-btn btn-sm" data-tf="4H" onclick="setTf('4h')">4H</button>
                </div>
                <div class="ribbon-group">
                    <span class="ribbon-label">SLOTS //</span>
                    <button class="parallel-btn hud-btn btn-sm" data-val="1" onclick="setParallel(1)">1X</button>
                    <button class="parallel-btn hud-btn btn-sm" data-val="2" onclick="setParallel(2)">2X</button>
                    <button class="parallel-btn hud-btn btn-sm" data-val="3" onclick="setParallel(3)">3X</button>
                    <button class="parallel-btn hud-btn btn-sm" data-val="4" onclick="setParallel(4)">4X</button>
                </div>
                <div class="ribbon-group">
                    <span class="ribbon-label">ALLOC //</span>
                    <button class="budget-btn hud-btn btn-sm" data-val="500" onclick="setBudget(500)">500</button>
                    <button class="budget-btn hud-btn btn-sm" data-val="1000" onclick="setBudget(1000)">1K</button>
                    <button class="budget-btn hud-btn btn-sm" data-val="2000" onclick="setBudget(2000)">2K</button>
                    <button class="budget-btn hud-btn btn-sm" data-val="5000" onclick="setBudget(5000)">5K</button>
                </div>
            </div>
        </header>

        <!-- TELEMETRY STATUS BAR -->
        <div class="hud-frame telemetry-banner">
            <span id="current-stage" class="c-amber">{{ CURRENT_STAGE }}</span>
            <span id="last-update-tag" class="c-muted">SYNC: --:--:--</span>
        </div>

        <!-- 4 KPI MODULY -->
        <section class="kpi-grid">
            <div class="hud-frame kpi-card"><div class="kpi-title">PRECISION / WIN RATE</div><div class="kpi-val val-cyan" id="stat-winrate">0.0%</div><div class="kpi-sub">Tactical hit efficiency</div></div>
            <div class="hud-frame kpi-card"><div class="kpi-title">MISSIONS EXECUTED</div><div class="kpi-val" id="stat-trades">0</div><div class="kpi-sub">Completed cycles</div></div>
            <div class="hud-frame kpi-card"><div class="kpi-title">VICTORY / LOSS</div><div class="kpi-val" id="stat-winloss">0W / 0L</div><div class="kpi-sub">Positive vs negative exits</div></div>
            <div class="hud-frame kpi-card"><div class="kpi-title">NET REACTOR YIELD</div><div class="kpi-val" id="stat-pnl">+0.00 $</div><div class="kpi-sub" id="stat-pnl-sub">Gross: +0.00 $ | Tax: -0.00 $</div></div>
        </section>

        <!-- KONFIGURACNY PANEL STRATEGIE -->
        <section class="hud-frame config-deck">
            <div class="config-row">
                <div class="deck-fields">
                    <span class="deck-tag">[SHIELD &amp; TARGETS]</span>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-tp" class="hud-check" {% if SETTINGS.use_tp %}checked{% endif %}>
                        <label for="s-use-tp">TP (%):</label>
                        <input type="number" id="s-tp-pct" class="hud-input" step="0.1" value="{{ SETTINGS.tp_pct }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-sl" class="hud-check" {% if SETTINGS.use_sl %}checked{% endif %}>
                        <label for="s-use-sl">SL (%):</label>
                        <input type="number" id="s-sl-pct" class="hud-input" step="0.1" value="{{ SETTINGS.sl_pct }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-be" class="hud-check" {% if SETTINGS.use_be %}checked{% endif %}>
                        <label for="s-use-be">BE Trigger (%):</label>
                        <input type="number" id="s-be-trig" class="hud-input" step="0.05" value="{{ SETTINGS.be_trigger_pct }}">
                        <label for="s-be-off">Lock (+%):</label>
                        <input type="number" id="s-be-off" class="hud-input" step="0.05" value="{{ SETTINGS.be_offset_pct }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-sar-exit" class="hud-check" {% if SETTINGS.use_sar_exit %}checked{% endif %}>
                        <label for="s-use-sar-exit">SAR Reversal Exit</label>
                    </div>
                </div>
                <button class="hud-btn btn-online" onclick="saveEngineSettings()">UPLOAD CONFIG</button>
            </div>

            <div class="config-row config-sep">
                <div class="deck-fields">
                    <span class="deck-tag">[SENSOR MATRIX]</span>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-ha" class="hud-check" {% if SETTINGS.use_ha_indicators %}checked{% endif %}>
                        <label for="s-use-ha">HA Smoothing</label>
                    </div>
                    <div class="deck-field">
                        <label for="s-sar-start">SAR Step:</label>
                        <input type="number" id="s-sar-start" class="hud-input" step="0.005" value="{{ SETTINGS.sar_start }}">
                    </div>
                    <div class="deck-field">
                        <label for="s-sar-win">Entry Window (Bars):</label>
                        <input type="number" id="s-sar-win" class="hud-input" style="width:48px;" min="1" max="6" value="{{ SETTINGS.sar_entry_window }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-ema" class="hud-check" {% if SETTINGS.use_ema_filter %}checked{% endif %}>
                        <label for="s-use-ema">EMA Filter:</label>
                        <input type="number" id="s-ema-len" class="hud-input" step="10" value="{{ SETTINGS.ema_len }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-t3" class="hud-check" {% if SETTINGS.use_t3_filter %}checked{% endif %}>
                        <label for="s-use-t3">T3 (Fast/Slow):</label>
                        <input type="number" id="s-t3-fast" class="hud-input" style="width:46px;" value="{{ SETTINGS.t3_fast_len }}">
                        <input type="number" id="s-t3-slow" class="hud-input" style="width:46px;" value="{{ SETTINGS.t3_slow_len }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-use-adx" class="hud-check" {% if SETTINGS.use_adx_filter %}checked{% endif %}>
                        <label for="s-use-adx">ADX Min:</label>
                        <input type="number" id="s-adx-min" class="hud-input" step="1" value="{{ SETTINGS.adx_min }}">
                    </div>
                </div>
            </div>

            <div class="config-row config-sep">
                <div class="deck-fields">
                    <span class="deck-tag">[ENGINE PARAMETERS]</span>
                    <div class="deck-field">
                        <label for="s-cooldown">Cooldown (s):</label>
                        <input type="number" id="s-cooldown" class="hud-input" value="{{ SETTINGS.reentry_cooldown_sec }}">
                    </div>
                    <div class="deck-field">
                        <input type="checkbox" id="s-sim-fees" class="hud-check" {% if SETTINGS.simulate_fees %}checked{% endif %}>
                        <label for="s-sim-fees">Simulate Exchange Fee</label>
                    </div>
                    <div class="deck-field">
                        <label for="s-fee-pct">1-Side Fee (%):</label>
                        <input type="number" id="s-fee-pct" class="hud-input" step="0.01" value="{{ SETTINGS.taker_fee_pct }}">
                    </div>
                </div>
            </div>
        </section>

        <!-- AKTIVNE POZICIE -->
        <section>
            <div class="sec-head"><span class="sec-title">// ENGAGED TARGETS (ACTIVE POSITIONS)</span></div>
            <div class="hud-frame table-wrap">
                <table>
                    <thead><tr><th>SECTOR</th><th>DEPLOYED</th><th>ENTRY</th><th>LIVE PRICE</th><th>TP / SHIELD</th><th>ALLOC</th><th>NET YIELD &amp; TRAJECTORY</th><th>OVERRIDE</th></tr></thead>
                    <tbody id="active-trades-body"><tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:16px;">NO ACTIVE TARGETS LOCKED.</td></tr></tbody>
                </table>
            </div>
        </section>

        <!-- RADAR / SKENER PAROV -->
        <section>
            <div class="sec-head"><span class="sec-title">// DEEP SPACE SECTOR RADAR</span></div>
            <div class="hud-frame table-wrap">
                <table>
                    <thead><tr><th>SECTOR</th><th>LIVE TELEMETRY</th><th>SENSOR DIAGNOSTICS</th><th>STATUS</th></tr></thead>
                    <tbody id="scanner-body"><tr><td colspan="4" style="text-align:center;color:var(--text-muted);padding:16px;">INITIALIZING RADAR ARRAY...</td></tr></tbody>
                </table>
            </div>
        </section>

        <!-- HISTORIA -->
        <section>
            <div class="sec-head">
                <span class="sec-title">// MISSION ARCHIVE</span>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <button class="hud-btn btn-sm" onclick="clearStuckTrades()">PURGE STUCK SLOTS</button>
                    <button class="hud-btn btn-sm" onclick="clearHistory()">WIPE ARCHIVE</button>
                </div>
            </div>
            <div class="hud-frame table-wrap">
                <table>
                    <thead><tr><th>TIME</th><th>SECTOR</th><th>EXIT VECTOR</th><th>NET YIELD</th><th>FEE</th></tr></thead>
                    <tbody id="history-body"><tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">ARCHIVE EMPTY.</td></tr></tbody>
                </table>
            </div>
        </section>

        <!-- SYSTEMOVE LOGY -->
        <section>
            <div class="sec-head">
                <span class="sec-title">// QUANTUM KERNEL STREAM</span>
                <button class="hud-btn btn-sm" onclick="clearLogs()">FLUSH STREAM</button>
            </div>
            <div class="hud-frame terminal-logs" id="logs-container"><div class="log-line">Awaiting telemetry stream...</div></div>
        </section>
    </div>
    <div class="toast-stack" id="toast-container"></div>

    <script>
        let activeTfUi = "{{ CURRENT_TIMEFRAME|upper }}";
        let activeParallelUi = {{ SETTINGS.max_parallel|int }};
        let activeBudgetUi = {{ SETTINGS.max_budget_cap|int }};

        function escapeHtml(val) {
            return String(val ?? "")
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;")
                .replace(/'/g, "&#39;");
        }

        function syncControlHighlights() {
            document.querySelectorAll(".tf-btn").forEach((btn) => {
                const bTf = (btn.getAttribute("data-tf") || "").toUpperCase();
                btn.classList.toggle("btn-engaged", bTf === String(activeTfUi || "").toUpperCase());
            });
            document.querySelectorAll(".parallel-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                btn.classList.toggle("btn-engaged", bVal === parseInt(activeParallelUi || 0, 10));
            });
            document.querySelectorAll(".budget-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                btn.classList.toggle("btn-engaged", bVal === parseInt(activeBudgetUi || 0, 10));
            });
            document.getElementById("header-tf").textContent = String(activeTfUi || "8M").toUpperCase();
            document.getElementById("header-parallel").textContent = String(activeParallelUi || 1) + "X";
            document.getElementById("header-budget").textContent = String(activeBudgetUi || 1000) + " USDC";
        }

        function showToast(msg) {
            const c = document.getElementById("toast-container");
            const el = document.createElement("div");
            el.className = "hud-toast";
            el.textContent = "// " + msg;
            c.appendChild(el);
            setTimeout(() => el.remove(), 3000);
        }

        async function postApi(url) {
            const r = await fetch(url, { method: "POST" });
            return await r.json();
        }

        async function toggleBot() {
            const js = await postApi("/api/toggle-bot");
            if (js.status === "success") {
                const btn = document.getElementById("bot-btn");
                const led = document.getElementById("reactor-led");
                btn.textContent = js.is_bot_active ? "CORE: ONLINE" : "CORE: PAUSED";
                btn.className = "hud-btn " + (js.is_bot_active ? "btn-online" : "btn-offline");
                led.className = "reactor-dot" + (js.is_bot_active ? "" : " paused");
                showToast("REACTOR CORE: " + (js.is_bot_active ? "ONLINE" : "PAUSED"));
                refreshStatus();
            }
        }

        async function toggleCompounding() {
            const js = await postApi("/api/toggle-compounding");
            if (js.status === "success") {
                const btn = document.getElementById("compounding-btn");
                btn.textContent = "COMPOUND: " + (js.compounding_enabled ? "ON" : "OFF");
                btn.className = "hud-btn " + (js.compounding_enabled ? "btn-engaged" : "");
                showToast("COMPOUNDING: " + (js.compounding_enabled ? "ENGAGED" : "OFF"));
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
                showToast("RADAR TF: " + activeTfUi);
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
                showToast("SLOTS: " + activeParallelUi + "X");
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
                showToast("ALLOCATION: " + activeBudgetUi + " USDC");
                refreshStatus();
            }
        }

        async function saveEngineSettings() {
            const sarVal = parseFloat(document.getElementById("s-sar-start").value);
            const payload = {
                reentry_cooldown_sec: parseInt(document.getElementById("s-cooldown").value, 10),
                simulate_fees: document.getElementById("s-sim-fees").checked,
                taker_fee_pct: parseFloat(document.getElementById("s-fee-pct").value),

                use_tp: document.getElementById("s-use-tp").checked,
                tp_pct: parseFloat(document.getElementById("s-tp-pct").value),
                use_sl: document.getElementById("s-use-sl").checked,
                sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                use_be: document.getElementById("s-use-be").checked,
                be_trigger_pct: parseFloat(document.getElementById("s-be-trig").value),
                be_offset_pct: parseFloat(document.getElementById("s-be-off").value),
                use_sar_exit: document.getElementById("s-use-sar-exit").checked,

                use_ha_indicators: document.getElementById("s-use-ha").checked,
                sar_start: sarVal,
                sar_inc: sarVal,
                sar_entry_window: parseInt(document.getElementById("s-sar-win").value, 10),
                use_ema_filter: document.getElementById("s-use-ema").checked,
                ema_len: parseInt(document.getElementById("s-ema-len").value, 10),
                use_t3_filter: document.getElementById("s-use-t3").checked,
                t3_fast_len: parseInt(document.getElementById("s-t3-fast").value, 10),
                t3_slow_len: parseInt(document.getElementById("s-t3-slow").value, 10),
                use_adx_filter: document.getElementById("s-use-adx").checked,
                adx_min: parseFloat(document.getElementById("s-adx-min").value),
            };
            const r = await fetch("/api/update-engine-settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const js = await r.json();
            if (js.status === "success") {
                showToast("CONFIG UPLOADED TO CORE");
                refreshStatus();
            }
        }

        async function sellNow() { const js = await postApi("/api/sell-now"); if (js.status === "success") { showToast("JETTISONED: " + (js.sold || []).join(", ")); refreshStatus(); } }
        async function sellSingleCoin(c) { const js = await postApi("/api/sell-coin/" + c); if (js.status === "success") { showToast("CLOSED: " + js.sold); refreshStatus(); } }
        async function clearStuckTrades() { const js = await postApi("/api/clear-stuck-trades"); if (js.status === "success") { showToast("PURGED: " + (js.cleared || 0)); refreshStatus(); } }
        async function clearHistory() { const js = await postApi("/api/clear-history"); if (js.status === "success") { showToast("ARCHIVE WIPED"); refreshStatus(); } }
        async function clearLogs() { await postApi("/api/clear-logs"); refreshStatus(); }

        async function manualBuyCustom() {
            const inp = document.getElementById("custom-coin");
            const coin = (inp.value || "").trim().toUpperCase();
            if (!coin) return;
            const js = await postApi("/api/manual-buy/" + coin);
            if (js.status === "success") { inp.value = ""; showToast("DEPLOYED: " + js.symbol); refreshStatus(); }
            else showToast(js.message || "ERROR");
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
                document.getElementById("last-update-tag").textContent = "SYNC: " + (d.server_time || "--:--:--");

                const st = d.stats || {};
                document.getElementById("stat-winrate").textContent = Number(st.win_rate || 0).toFixed(1) + "%";
                document.getElementById("stat-trades").textContent = String(st.total_trades || 0);
                document.getElementById("stat-winloss").textContent = (st.wins || 0) + "W / " + (st.losses || 0) + "L";
                const netPnl = Number(st.total_pnl || 0);
                const pnlEl = document.getElementById("stat-pnl");
                pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                pnlEl.className = "kpi-val " + (netPnl >= 0 ? "c-green" : "c-red");
                document.getElementById("stat-pnl-sub").textContent = "Gross: " + Number(st.gross_pnl || 0).toFixed(2) + " $ | Tax: -" + Number(st.total_fees || 0).toFixed(2) + " $";

                const act = d.active_trades || {};
                const keys = Object.keys(act);
                document.getElementById("sell-btn").disabled = keys.length === 0;
                const actBody = document.getElementById("active-trades-body");
                if (!keys.length) {
                    actBody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:16px;">NO ACTIVE TARGETS LOCKED.</td></tr>';
                } else {
                    const tpTarget = Number(srvSettings.tp_pct || 1.1);
                    const slTarget = Number(srvSettings.sl_pct || 1.5);
                    actBody.innerHTML = keys.map((c) => {
                        const t = act[c];
                        const p = Number(t.live_pnl_pct || 0);
                        const u = Number(t.live_pnl_usdc || 0);
                        const cls = u >= 0 ? "c-green" : "c-red";
                        const tpStr = t.tp_price ? Number(t.tp_price).toFixed(4) : "OFF";
                        const slStr = t.be_active ? ("BE:" + Number(t.be_stop_price).toFixed(4)) : (t.sl_price ? Number(t.sl_price).toFixed(4) : "OFF");
                        const pctBar = u >= 0 ? Math.min(100, (p / Math.max(0.1, tpTarget)) * 100) : Math.min(100, (Math.abs(p) / Math.max(0.1, slTarget)) * 100);
                        const barCls = u >= 0 ? "bar-fill-pos" : "bar-fill-neg";
                        return '<tr><td><b class="val-cyan">' + escapeHtml(t.market_pair) + '</b></td><td>' + escapeHtml(t.bought_at || "--") + '</td><td>' + Number(t.entry_price).toFixed(4) + '</td><td>' + Number(t.current_price).toFixed(4) + '</td><td>' + tpStr + ' / ' + slStr + '</td><td>' + Number(t.invested_usdc || 0).toFixed(2) + ' $</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + p.toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)<div class="bar-track"><div class="' + barCls + '" style="width:' + pctBar.toFixed(0) + '%"></div></div></td><td><button class="hud-btn btn-sm btn-danger" onclick="sellSingleCoin(\'' + escapeHtml(c) + '\')">EXIT</button></td></tr>';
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
                        const rowCls = col !== "muted" ? "row-" + col : "";
                        return '<tr class="' + rowCls + '"><td><b>' + escapeHtml(x.symbol) + '</b></td><td>' + Number(x.price || 0).toFixed(5) + '</td><td>' + escapeHtml(x.signal_note || "--") + '</td><td><span class="' + badgeCls + '">' + escapeHtml(x.exec_signal || x.signal) + '</span></td></tr>';
                    }).join("");
                }

                const hist = d.history || [];
                const hBody = document.getElementById("history-body");
                if (hist.length) {
                    hBody.innerHTML = hist.slice(0, 30).map((h) => {
                        const u = Number(h.pnl_usdc || 0);
                        const cls = u >= 0 ? "c-green" : "c-red";
                        return '<tr><td>' + escapeHtml(h.time) + '</td><td><b>' + escapeHtml(h.symbol) + '</b></td><td>' + escapeHtml(h.reason) + '</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + Number(h.pnl_pct || 0).toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)</td><td>-' + Number(h.fee_usdc || 0).toFixed(2) + ' $</td></tr>';
                    }).join("");
                } else {
                    hBody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">ARCHIVE EMPTY.</td></tr>';
                }

                const logs = d.logs || [];
                const lBox = document.getElementById("logs-container");
                if (logs.length) lBox.innerHTML = logs.slice(0, 80).map((l) => '<div class="log-line">' + escapeHtml(l) + '</div>').join("");
            } catch (err) {
                console.error("refreshStatus error:", err);
            }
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
        "balance": round(balance, 2),
        "balance_ccy": ACTIVE_BALANCE_CCY,
        "server_time": get_sk_time_str(),
        "stats": calculate_stats(),
        "settings": SETTINGS,
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:80],
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
