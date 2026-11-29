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

ALLOWED_TIMEFRAMES = ["5m", "8m", "10m", "15m", "20m", "30m", "45m", "2h", "4h"]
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
CURRENT_STAGE = "STAV: Cisty start bota (Bjorgum T3 + HA + Fib 0.786 + TP/TTP + Shadow + AI Top Gainer)..."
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
SHADOW_TRADES: dict[str, dict] = {}
SHADOW_STATS: dict = {
    "total_trades": 0,
    "wins": 0,
    "losses": 0,
    "total_pnl": 0.0,
    "history": [],
}
TOP_GAINERS_AI: list[dict] = []
AI_BEST_GAIN_TOKEN: dict | None = None

LAST_TRADE_TIME: dict[str, float] = {}
LAST_BUY_PRICE_BY_COIN: dict[str, float] = {}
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
    "use_btc_filter": False,
    "reentry_cooldown_sec": 120,
    # Shadow (imaginarny) rezim & AI Top Gainer scanner
    "shadow_enabled": True,
    "ai_auto_focus_best_gainer": False,
    "ai_min_safety_score": 55.0,
    "top_gainer_limit": 12,
    # Bjorgum indikatory (Tilson T3 + Heikin-Ashi)
    "t3_fast_len": 5,
    "t3_slow_len": 8,
    "t3_alpha": 0.7,
    "forbid_red_ha_buy": True,
    "require_yellow_ha_buy": True,
    "require_yellow_blue_border": True,
    "require_t3_fast_flip_blue": True,
    "sell_on_blue_red_outline_candle": True,
    # Fibonacci & TP nastavenia (jediny mozny nakup na pretinani 0.786)
    "fib_pivot_len": 2,
    "fib_buy_level": 0.786,
    "fib_tp_level": 1.272,
    "fib_cross_tolerance_pct": 0.35,
    "use_fixed_tp": True,
    "fixed_tp_pct": 2.2,
    "require_fib_buy_cross": True,
    "require_next_buy_above_fib": True,
    "lock_at_fib_1272": True,
    # Ochrany rizika (SL, TS, BE, TTP)
    "use_fixed_sl": False,
    "fixed_sl_pct": 1.5,
    "use_trailing": True,
    "trail_pct": 1.5,
    "use_breakeven": True,
    "be_trigger_pct": 1.2,
    "use_trailing_tp": True,
    "ttp_callback_pct": 0.4,
    # Ochrana proti nakupu na vrchole (anti-top / anti-chase)
    "use_anti_top": True,
    "max_candle_pump_pct": 0.9,
    "max_t3_dist_pct": 0.7,
    "max_upper_wick_ratio": 0.45,
    "max_entry_slip_pct": 0.35,
    # Poplatky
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
    elif any(k in upper for k in ["NAKUP", "UZAVRETA POZICIA", "PREDAJ", "BUY", "SELL", "SHADOW"]):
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


def record_shadow_closed_trade(symbol: str, pnl_pct: float, pnl_usdc: float, reason: str):
    SHADOW_STATS["total_trades"] = int(SHADOW_STATS.get("total_trades", 0)) + 1
    if pnl_usdc >= 0:
        SHADOW_STATS["wins"] = int(SHADOW_STATS.get("wins", 0)) + 1
    else:
        SHADOW_STATS["losses"] = int(SHADOW_STATS.get("losses", 0)) + 1
    SHADOW_STATS["total_pnl"] = round(safe_float(SHADOW_STATS.get("total_pnl"), 0.0) + pnl_usdc, 2)
    SHADOW_STATS.setdefault("history", []).insert(0, {
        "time": get_sk_time_str(),
        "symbol": symbol,
        "pnl_pct": round(pnl_pct, 2),
        "pnl_usdc": round(pnl_usdc, 2),
        "reason": reason,
    })
    if len(SHADOW_STATS["history"]) > 100:
        SHADOW_STATS["history"] = SHADOW_STATS["history"][:100]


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


def save_persistent_data():
    try:
        _ensure_parent_dir(STATE_FILE)
        _prune_old_logs()
        payload = {
            "settings": SETTINGS,
            "active_trades": ACTIVE_TRADES,
            "shadow_trades": SHADOW_TRADES,
            "shadow_stats": SHADOW_STATS,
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
    global SETTINGS, ACTIVE_TRADES, SHADOW_TRADES, SHADOW_STATS, LAST_BUY_PRICE_BY_COIN, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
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
        saved_shadow = payload.get("shadow_trades")
        if isinstance(saved_shadow, dict):
            SHADOW_TRADES.clear()
            SHADOW_TRADES.update(saved_shadow)
        saved_sh_stats = payload.get("shadow_stats")
        if isinstance(saved_sh_stats, dict):
            SHADOW_STATS.update(saved_sh_stats)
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


# --- BJORGUM & FIBONACCI INDIKATORY ---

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


def compute_heikin_ashi_series(closed_candles: list) -> tuple[list[float], list[float], list[float], list[float]]:
    ha_o, ha_h, ha_l, ha_c = [], [], [], []
    for i, c in enumerate(closed_candles):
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


def compute_pivot_fib_levels(
    ha_highs: list[float],
    ha_lows: list[float],
    pivot_len: int,
    buy_level: float = 0.786,
    tp_level: float = 1.272,
) -> tuple[float | None, float | None, float | None, float | None]:
    p_len = max(1, min(10, int(pivot_len)))
    n = len(ha_highs)
    last_high = None
    last_low = None
    for i in range(n):
        if i >= 2 * p_len:
            p_idx = i - p_len
            left_h = ha_highs[p_idx - p_len: p_idx]
            right_h = ha_highs[p_idx + 1: p_idx + p_len + 1]
            cand_h = ha_highs[p_idx]
            if left_h and right_h and all(cand_h > x for x in left_h) and all(cand_h >= x for x in right_h):
                last_high = cand_h

            left_l = ha_lows[p_idx - p_len: p_idx]
            right_l = ha_lows[p_idx + 1: p_idx + p_len + 1]
            cand_l = ha_lows[p_idx]
            if left_l and right_l and all(cand_l < x for x in left_l) and all(cand_l <= x for x in right_l):
                last_low = cand_l

    fib_buy = None
    fib_tp = None
    if last_high is not None and last_low is not None and last_high > last_low:
        rng = last_high - last_low
        fib_buy = last_high - rng * float(buy_level)
        fib_tp = last_high + rng * max(0.0, float(tp_level) - 1.0)
    return last_high, last_low, fib_buy, fib_tp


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


def scan_top_gainers_ai_sync(bar_tf: str = "15m") -> tuple[list[dict], dict | None]:
    """
    Skenuje OKX Spot Top Gainers (USDC aj USDT spot pary s dostatocnou likviditou)
    a cez AI skoring vyhodnoti najlepsi a najistejsi token.
    """
    global TOP_GAINERS_AI, AI_BEST_GAIN_TOKEN
    try:
        res = okx_public_request_sync("/api/v5/market/tickers?instType=SPOT")
        if res.get("code") != "0" or not res.get("data"):
            return TOP_GAINERS_AI, AI_BEST_GAIN_TOKEN

        rows = []
        for t in res["data"]:
            inst = str(t.get("instId") or "")
            if inst in EXCLUDED_SYMBOLS:
                continue
            if not (inst.endswith("-USDC") or inst.endswith("-USDT")):
                continue
            last_p = safe_float(t.get("last"), 0.0)
            open_24h = safe_float(t.get("open24h"), 0.0)
            high_24h = safe_float(t.get("high24h"), last_p)
            low_24h = safe_float(t.get("low24h"), last_p)
            vol_quote = safe_float(t.get("volCcy24h"), 0.0)
            if last_p <= 0 or open_24h <= 0 or vol_quote < 1_000_000.0:
                continue
            chg_pct = ((last_p - open_24h) / open_24h) * 100.0
            rows.append({
                "symbol": inst,
                "last": last_p,
                "open24h": open_24h,
                "high24h": high_24h,
                "low24h": low_24h,
                "chg_24h_pct": chg_pct,
                "vol_24h": vol_quote,
            })

        limit_n = max(3, min(25, int(SETTINGS.get("top_gainer_limit", 12))))
        top_gainers_raw = sorted(rows, key=lambda x: x["chg_24h_pct"], reverse=True)[:limit_n]

        scored: list[dict] = []
        for idx_rank, item in enumerate(top_gainers_raw, start=1):
            chg = item["chg_24h_pct"]
            vol = item["vol_24h"]
            last_p = item["last"]
            hi_24 = item["high24h"]
            lo_24 = item["low24h"]

            liq_score = max(0.0, min(30.0, (math.log10(max(vol, 1.0)) - 5.8) * 11.0))
            if 5.0 <= chg <= 25.0:
                mom_score = 25.0
            elif 25.0 < chg <= 45.0:
                mom_score = 17.0
            elif chg > 45.0:
                mom_score = 8.0
            else:
                mom_score = max(3.0, chg * 4.0)

            span = max(hi_24 - lo_24, 1e-9)
            pos_range = (last_p - lo_24) / span
            if 0.55 <= pos_range <= 0.88:
                range_score = 20.0
            elif 0.35 <= pos_range < 0.55 or 0.88 < pos_range <= 0.96:
                range_score = 13.0
            else:
                range_score = 7.0

            tech_score = 12.0
            note = "Likvidny gainer"
            c_key = item["symbol"].split("-")[0]
            if c_key in MARKET_SCANNER_CACHE:
                sc = MARKET_SCANNER_CACHE[c_key]
                if sc.get("signal") == "BUY":
                    tech_score = 25.0
                    note = "EXAKTNY VSTUP: 0.786 + zlta/modry lem + T3 modra"
                elif sc.get("ha_state") == "ZLTA (REV)":
                    tech_score = 20.0
                    note = "Zlta obratova HA sviecka"
                elif sc.get("ha_state") == "MODRA":
                    tech_score = 16.0
                    note = "Modry trend"

            ai_score = round(min(99.0, max(1.0, liq_score + mom_score + range_score + tech_score)), 1)
            overheat = max(0.0, (chg - 25.0) * 0.85)
            safety_score = round(min(99.0, max(10.0, liq_score * 2.0 + range_score * 1.4 + tech_score * 0.8 - overheat)), 1)

            scored.append({
                "rank": idx_rank,
                "symbol": item["symbol"],
                "last": last_p,
                "chg_24h_pct": round(chg, 2),
                "vol_24h": round(vol, 0),
                "ai_score": ai_score,
                "safety_score": safety_score,
                "note": note,
            })

        ranked_ai = sorted(scored, key=lambda x: (x["ai_score"] * 0.55 + x["safety_score"] * 0.45), reverse=True)
        best = ranked_ai[0] if ranked_ai else None
        TOP_GAINERS_AI = scored
        AI_BEST_GAIN_TOKEN = best
        return scored, best
    except Exception as e:
        log_event(f"Chyba pri AI skene Top Gainers: {e}")
        return TOP_GAINERS_AI, AI_BEST_GAIN_TOKEN


async def scan_top_gainers_ai(bar_tf: str = "15m") -> tuple[list[dict], dict | None]:
    return await asyncio.to_thread(scan_top_gainers_ai_sync, bar_tf)


def evaluate_bjorgum_fib_strategy_sync(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    """
    Jediny mozny nakup:
      - ZLTA sviecka ohranicena MODROU linkou (modry knot / modry lem / prechod na zltu)
      - pri PRETINANI hladiny 0.786 (ziadne nakupy vysoko nad hladinou 0.786)
      - a zaroven sa T3 Fast meni z CERVENEJ linky na MODRU.
    Predaj:
      - Nastaveny TP (Take Profit %), Fib 1.272 lock + Trailing TP, SL / BE / Trailing Stop,
        alebo modra sviecka s cervenym ohranicenim a cervenym knotom.
    """
    global MARKET_SCANNER_CACHE
    coin_key = symbol.split("-")[0]

    try:
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=120")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 25:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol, "price": 0.0, "t3_fast": 0.0, "fib_0786": 0.0,
                "fib_1272": 0.0, "ha_state": "--", "trade_status": "---",
                "tp1272_status": "--", "sell_signal_status": "--", "exec_signal": "CAKAJ",
                "signal": "CHYBA DAT", "is_green": False
            }
            return {"buy": False, "sell": False, "sell_reason": "", "fib_buy": None, "fib_tp": None, "last_closed_price": 0.0, "block_reason": ""}

        candles = list(reversed(res["data"]))
        closed = candles[:-1]
        n = len(closed)
        if n < 20:
            return {"buy": False, "sell": False, "sell_reason": "", "fib_buy": None, "fib_tp": None, "last_closed_price": 0.0, "block_reason": ""}

        ha_o, ha_h, ha_l, ha_c = compute_heikin_ashi_series(closed)
        fast_len = max(1, int(SETTINGS.get("t3_fast_len", 5)))
        slow_len = max(1, int(SETTINGS.get("t3_slow_len", 8)))
        alpha = max(0.05, min(0.99, safe_float(SETTINGS.get("t3_alpha"), 0.7)))

        t3_fast = calc_t3_series(ha_c, fast_len, alpha)
        t3_slow = calc_t3_series(ha_c, slow_len, alpha)

        pivot_len = max(1, min(10, int(SETTINGS.get("fib_pivot_len", 2))))
        fib_buy_lvl = safe_float(SETTINGS.get("fib_buy_level"), 0.786)
        fib_tp_lvl = max(1.01, safe_float(SETTINGS.get("fib_tp_level"), 1.272))

        _, _, fib_buy, fib_tp = compute_pivot_fib_levels(ha_h, ha_l, pivot_len, fib_buy_lvl, fib_tp_lvl)

        idx = n - 1
        c_now = ha_c[idx]
        o_now = ha_o[idx]
        h_now = ha_h[idx]
        l_now = ha_l[idx]

        is_red_ha = c_now < o_now
        is_blue_ha = c_now >= o_now

        # T3 Fast zmena z cervenej na modru
        t3_fast_blue_now = (idx >= 1) and (t3_fast[idx] > t3_fast[idx - 1])
        t3_fast_red_prev = (idx >= 2) and (t3_fast[idx - 1] <= t3_fast[idx - 2])
        if bool(SETTINGS.get("require_t3_fast_flip_blue", True)):
            t3_fast_cond = t3_fast_blue_now and t3_fast_red_prev
        else:
            t3_fast_cond = t3_fast_blue_now

        # Zlta sviecka + modre ohranicenie (modry knot / modry lem)
        is_yellow_ha_now = (c_now > t3_slow[idx]) and (t3_fast[idx] <= t3_slow[idx])
        was_yellow_ha_prev = (idx >= 1) and (ha_c[idx - 1] > t3_slow[idx - 1]) and (t3_fast[idx - 1] <= t3_slow[idx - 1])
        if bool(SETTINGS.get("require_yellow_ha_buy", True)):
            yellow_ha_cond = is_yellow_ha_now and (not was_yellow_ha_prev)
        else:
            yellow_ha_cond = is_yellow_ha_now or is_blue_ha

        ha_rng = max(1e-9, h_now - l_now)
        lower_wick = max(0.0, min(o_now, c_now) - l_now)
        upper_wick = max(0.0, h_now - max(o_now, c_now))
        has_blue_border = (
            (lower_wick / ha_rng >= 0.14)
            or (upper_wick / ha_rng >= 0.14)
            or (t3_fast_blue_now and abs(l_now - t3_fast[idx]) / max(c_now, 1e-9) <= 0.0045)
        )
        if bool(SETTINGS.get("require_yellow_blue_border", True)):
            yellow_ha_cond = yellow_ha_cond and has_blue_border

        # Pretinanie hladiny 0.786 (nie vysoko nad hladinou)
        tol_pct = max(0.05, safe_float(SETTINGS.get("fib_cross_tolerance_pct"), 0.35)) / 100.0
        fib_cross_cond = False
        not_too_high_above_fib = True
        if fib_buy is not None and fib_buy > 0:
            tol_abs = fib_buy * tol_pct
            prev_low = ha_l[idx - 1] if idx >= 1 else l_now
            prev_cl = ha_c[idx - 1] if idx >= 1 else c_now
            touched_or_crossed = (
                (l_now <= fib_buy + tol_abs and h_now >= fib_buy - tol_abs)
                or (prev_cl <= fib_buy + tol_abs and c_now >= fib_buy - tol_abs)
                or (prev_low <= fib_buy + tol_abs and c_now >= fib_buy - tol_abs)
            )
            if bool(SETTINGS.get("require_fib_buy_cross", True)):
                fib_cross_cond = touched_or_crossed
            else:
                fib_cross_cond = c_now >= fib_buy - tol_abs
            not_too_high_above_fib = c_now <= fib_buy * (1.0 + tol_pct * 1.25)

        # Modra sviecka s cervenym ohranicenim a cervenym knotom (predajny signal)
        raw_h = safe_float(closed[idx][2])
        raw_l = safe_float(closed[idx][3])
        raw_o = safe_float(closed[idx][1])
        raw_c = safe_float(closed[idx][4])
        body_top = max(raw_o, raw_c)
        raw_upper_wick = max(0.0, raw_h - body_top)
        candle_rng = max(1e-9, raw_h - raw_l)
        has_red_outline_and_wick = (
            is_blue_ha
            and ((t3_fast[idx] < t3_fast[idx - 1] if idx >= 1 else False) or (c_now < t3_slow[idx] and t3_fast[idx] >= t3_slow[idx]))
            and (raw_upper_wick / candle_rng >= 0.25 or raw_c < raw_o)
        )
        blue_red_outline_exit = bool(SETTINGS.get("sell_on_blue_red_outline_candle", True)) and has_red_outline_and_wick

        is_in_trade = coin_key in ACTIVE_TRADES
        final_buy = False
        block_reason = ""

        if not is_in_trade:
            raw_setup = t3_fast_cond and yellow_ha_cond and fib_cross_cond
            if raw_setup:
                if not not_too_high_above_fib:
                    block_reason = f"Zakaz nakupu nad hladinou Fib {fib_buy_lvl} (cena prilis vysoko nad 0.786)"
                elif bool(SETTINGS.get("forbid_red_ha_buy", True)) and is_red_ha:
                    block_reason = "Absolutny zakaz nakupu na cervenej HA sviecke"
                elif bool(SETTINGS.get("require_next_buy_above_fib", True)) and coin_key in LAST_BUY_PRICE_BY_COIN and fib_buy is not None:
                    if c_now <= fib_buy:
                        block_reason = f"Dalsi nakup povoleny len nad Fib {fib_buy_lvl} ({fib_buy:.4f})"
                if not block_reason and bool(SETTINGS.get("use_anti_top", True)):
                    pump_pct = ((raw_c - raw_o) / raw_o * 100.0) if raw_o > 0 else 0.0
                    t3_dist_pct = ((c_now - t3_fast[idx]) / t3_fast[idx] * 100.0) if t3_fast[idx] > 0 else 0.0
                    wick_ratio = raw_upper_wick / candle_rng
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
                if is_red_ha and bool(SETTINGS.get("forbid_red_ha_buy", True)) and (t3_fast_cond or fib_cross_cond):
                    block_reason = "Zakaz nakupu: cervena HA sviecka"

        ha_lbl = ("ZLTA+MODRY LEM" if (is_yellow_ha_now and has_blue_border) else ("ZLTA (REV)" if is_yellow_ha_now else ("MODRA" if is_blue_ha else "CERVENA")))
        t_ref = ACTIVE_TRADES.get(coin_key)
        trade_status_txt = f"{safe_float(t_ref.get('entry_price')):.4f}" if t_ref else "---"
        tp1272_txt = "UZAMKNUTE/TTP" if (t_ref and t_ref.get("fib_1272_locked")) else (f"{fib_tp:.4f}" if fib_tp else "--")
        sell_sig_txt = "MODRA+CERV.KNOT" if has_red_outline_and_wick else "CAKA"

        if final_buy and not is_in_trade:
            exec_sig = "NAKUPIT (0.786 + ZLTA/MODRY LEM + T3)"
        elif block_reason and not is_in_trade:
            exec_sig = f"BLOK ({block_reason})"
        elif blue_red_outline_exit and is_in_trade:
            exec_sig = "PREDAT (MODRA+CERV.OBRYS)"
        elif is_in_trade:
            exec_sig = "DRZAT / TP / TTP"
        else:
            exec_sig = "CAKAJ"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": c_now,
            "t3_fast": round(t3_fast[idx], 5),
            "fib_0786": round(fib_buy, 5) if fib_buy is not None else 0.0,
            "fib_1272": round(fib_tp, 5) if fib_tp is not None else 0.0,
            "ha_state": ha_lbl,
            "trade_status": trade_status_txt,
            "tp1272_status": tp1272_txt,
            "sell_signal_status": sell_sig_txt,
            "exec_signal": exec_sig,
            "signal": "BUY" if final_buy else ("SELL" if blue_red_outline_exit else ("BLOK" if block_reason else ha_lbl)),
            "is_green": final_buy and (not is_red_ha),
        }

        return {
            "buy": False if exit_only_for_active else final_buy,
            "sell": blue_red_outline_exit,
            "sell_reason": f"Modra sviecka s cervenym ohranicenim/knotom ({symbol})" if blue_red_outline_exit else "",
            "fib_buy": fib_buy,
            "fib_tp": fib_tp,
            "last_closed_price": safe_float(closed[idx][4], c_now),
            "block_reason": block_reason,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "fib_buy": None, "fib_tp": None, "last_closed_price": 0.0, "block_reason": ""}


async def evaluate_bjorgum_fib_strategy(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_bjorgum_fib_strategy_sync, symbol, bar_tf, exit_only_for_active)


def _open_shadow_position(okx_symbol: str, price: float, budget_usdc: float, fib_buy: float | None, fib_tp: float | None):
    coin_name = okx_symbol.split("-")[0]
    if coin_name in SHADOW_TRADES or price <= 0 or budget_usdc <= 0:
        return
    tp_pct = max(0.1, safe_float(SETTINGS.get("fixed_tp_pct"), 2.2))
    sl_pct = max(0.1, safe_float(SETTINGS.get("fixed_sl_pct"), 1.5))
    SHADOW_TRADES[coin_name] = {
        "market_pair": okx_symbol,
        "entry_price": price,
        "current_price": price,
        "highest_price": price,
        "tp_price": price * (1.0 + tp_pct / 100.0),
        "sl_price": price * (1.0 - sl_pct / 100.0),
        "fib_buy_level": fib_buy,
        "fib_tp_level": fib_tp,
        "invested_usdc": budget_usdc,
        "amount": budget_usdc / price,
        "live_pnl_pct": 0.0,
        "live_pnl_usdc": 0.0,
        "opened_at": get_sk_time_str(),
    }
    log_event(f"[SHADOW BUY] {okx_symbol} @ {price:.4f} | TP: +{tp_pct:.2f}% ({price * (1.0 + tp_pct / 100.0):.4f})")


async def _monitor_shadow_positions():
    if not bool(SETTINGS.get("shadow_enabled", True)) or not SHADOW_TRADES:
        return
    use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", True))
    tp_pct = max(0.1, safe_float(SETTINGS.get("fixed_tp_pct"), 2.2))
    use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
    sl_pct = max(0.1, safe_float(SETTINGS.get("fixed_sl_pct"), 1.5))
    use_ts = bool(SETTINGS.get("use_trailing", True))
    ts_pct = max(0.1, safe_float(SETTINGS.get("trail_pct"), 1.5))

    for coin in list(SHADOW_TRADES.keys()):
        if coin not in SHADOW_TRADES:
            continue
        sh = SHADOW_TRADES[coin]
        sym = sh["market_pair"]
        t_res = await okx_public_request(f"/api/v5/market/ticker?instId={sym}")
        curr_p = safe_float(t_res["data"][0]["last"]) if t_res.get("code") == "0" and t_res.get("data") else safe_float(sh.get("current_price"), sh["entry_price"])
        if curr_p <= 0:
            continue
        entry_p = safe_float(sh["entry_price"], curr_p)
        hi_p = max(safe_float(sh.get("highest_price"), entry_p), curr_p)
        sh["current_price"] = curr_p
        sh["highest_price"] = hi_p
        sh["tp_price"] = entry_p * (1.0 + tp_pct / 100.0)
        sh["sl_price"] = entry_p * (1.0 - sl_pct / 100.0)

        pnl_pct = ((curr_p - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
        inv = safe_float(sh.get("invested_usdc"), 100.0)
        pnl_usdc = inv * (pnl_pct / 100.0)
        sh["live_pnl_pct"] = round(pnl_pct, 2)
        sh["live_pnl_usdc"] = round(pnl_usdc, 2)

        exit_reason = ""
        if use_fixed_tp and pnl_pct >= tp_pct:
            exit_reason = f"Shadow TP (+{pnl_pct:.2f}%)"
        elif use_fixed_sl and pnl_pct <= -sl_pct:
            exit_reason = f"Shadow SL ({pnl_pct:.2f}%)"
        elif use_ts and hi_p > entry_p and curr_p <= hi_p * (1.0 - ts_pct / 100.0):
            exit_reason = f"Shadow Trailing Stop (-{ts_pct}%)"

        if exit_reason:
            record_shadow_closed_trade(sym, pnl_pct, pnl_usdc, exit_reason)
            del SHADOW_TRADES[coin]
            log_event(f"[SHADOW SELL] {sym} @ {curr_p:.4f} | PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $) | {exit_reason}")


async def execute_autonomous_buy(okx_symbol: str, fib_buy: float | None = None, fib_tp: float | None = None, signal_close_price: float = 0.0):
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

        if bool(SETTINGS.get("shadow_enabled", True)):
            _open_shadow_position(okx_symbol, current_price, min(safe_budget, 250.0), fib_buy, fib_tp)

        if bool(SETTINGS.get("forbid_red_ha_buy", True)):
            chk = await evaluate_bjorgum_fib_strategy(okx_symbol, bar_tf=CURRENT_TIMEFRAME.lower())
            sc = MARKET_SCANNER_CACHE.get(coin_name, {})
            if sc.get("ha_state") == "CERVENA":
                log_event(f"Nakup {okx_symbol} zablokovany: HA sviecka je cervena.")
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

        coin_amount = float(formatted_sz)
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
        fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.5)
        fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None
        use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", True))
        fixed_tp_pct = safe_float(SETTINGS.get("fixed_tp_pct"), 2.2)
        fixed_tp_price = current_price * (1.0 + (fixed_tp_pct / 100.0))
        fib_tp_val = safe_float(fib_tp, 0.0) if (fib_tp and safe_float(fib_tp, 0.0) > current_price) else None

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "use_fixed_tp": use_fixed_tp,
            "fixed_tp_pct": fixed_tp_pct,
            "fixed_tp_price": fixed_tp_price,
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

        tp_info = f" | TP: +{fixed_tp_pct:.2f}% ({fixed_tp_price:.4f})" if use_fixed_tp else ""
        sl_info = f" | SL: -{fixed_sl_pct}% ({fixed_sl_price:.4f})" if (use_fixed_sl and fixed_sl_price) else ""
        log_event(
            f"NAKUP [0.786 + ZLTA/MODRY LEM + T3] [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f} {ACTIVE_BALANCE_CCY} | "
            f"Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}{tp_info}{sl_info}",
            persist=True,
        )
        send_telegram_msg(
            f"<b>NAKUP [0.786 + ZLTA/MODRY LEM + T3 · TF: {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>Par:</b> {okx_symbol}\n"
            f"<b>Vstup:</b> {current_price:.4f}\n"
            f"<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}"
            + (f"\n<b>TP:</b> +{fixed_tp_pct:.2f}% ({fixed_tp_price:.4f})" if use_fixed_tp else "")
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
    """
    Monitoruje otvorene pozicie a Shadow pozicie:
      0. Nastaveny Take Profit (TP %)
      1. Dotyk / prekonanie Fib 1.272 -> uzamkne cenu a aktivuje Trailing TP
      2. Fixny SL, Break-Even (BE), Trailing Stop (TS)
      3. Predaj pri modrej sviecke s cervenym ohranicenim a cervenym knotom
    """
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(3)
    while True:
        await _monitor_shadow_positions()

        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                CURRENT_STAGE = f"STAV: Bot aktivny (0.786 + ZLTA/MODRY LEM + T3 · Max {SETTINGS.get('max_parallel', 4)}x). Cakam na signal..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
            await asyncio.sleep(4)
            continue

        try:
            tf_str = CURRENT_TIMEFRAME.lower()
            use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", True))
            fixed_tp_pct = safe_float(SETTINGS.get("fixed_tp_pct"), 2.2)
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
                trade["use_fixed_tp"] = use_fixed_tp
                trade["fixed_tp_pct"] = fixed_tp_pct
                trade["fixed_tp_price"] = entry_p * (1.0 + (fixed_tp_pct / 100.0))

                use_fixed_sl_now = bool(SETTINGS.get("use_fixed_sl", False))
                fixed_sl_pct_now = safe_float(SETTINGS.get("fixed_sl_pct"), 1.5)
                fixed_sl_price_now = entry_p * (1.0 - (fixed_sl_pct_now / 100.0))
                trade["use_fixed_sl"] = use_fixed_sl_now
                trade["fixed_sl_pct"] = fixed_sl_pct_now
                trade["fixed_sl_price"] = fixed_sl_price_now

                if use_fixed_tp and gross_pnl_pct >= fixed_tp_pct:
                    await close_trade_position(coin, f"Nastaveny Take Profit TP (+{fixed_tp_pct:.2f}%)")
                    continue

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
                    await close_trade_position(coin, sig.get("sell_reason") or "Modra sviecka s cervenym ohranicenim/knotom")
                    continue

                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%)"
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(4)


async def autonomous_scanner_loop():
    global IS_SIDEWAYS_MARKET, MARKET_REGIME, LAST_SIDEWAYS_ALERT_TS, TOP_LIQUID_SYMBOLS
    await asyncio.sleep(3)
    log_event(f"Autonomny skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov + AI Top Gainer scanner.")
    scan_counter = 0
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 1))

            regime_now, sideways_now = await get_market_regime_and_sideways(tf_str)
            MARKET_REGIME = regime_now
            IS_SIDEWAYS_MARKET = sideways_now

            if scan_counter % 3 == 0:
                _, best_ai = await scan_top_gainers_ai(tf_str)
                if best_ai and bool(SETTINGS.get("ai_auto_focus_best_gainer", False)):
                    min_safe = safe_float(SETTINGS.get("ai_min_safety_score"), 55.0)
                    b_sym = str(best_ai.get("symbol") or "")
                    if b_sym.endswith("-USDC") and b_sym not in EXCLUDED_SYMBOLS and safe_float(best_ai.get("safety_score"), 0.0) >= min_safe:
                        if b_sym not in TOP_LIQUID_SYMBOLS:
                            TOP_LIQUID_SYMBOLS.insert(0, b_sym)
                            TOP_LIQUID_SYMBOLS[:] = TOP_LIQUID_SYMBOLS[:20]
            scan_counter += 1

            can_buy_now = IS_BOT_ACTIVE and (len(ACTIVE_TRADES) < max_allowed) and (await check_btc_health())

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue
                coin_name = symbol.split("-")[0]
                now_ts = time.time()
                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    continue

                sig = await evaluate_bjorgum_fib_strategy(symbol, bar_tf=tf_str, exit_only_for_active=False)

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
                    )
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
    global MARKET_REGIME, IS_SIDEWAYS_MARKET
    load_persistent_data()
    if ACTIVE_TRADES:
        log_event(f"Obnovenych {len(ACTIVE_TRADES)} otvorenych pozicii z pamate: {', '.join(ACTIVE_TRADES.keys())}", persist=True)
    await update_top_liquid_symbols()
    await scan_top_gainers_ai(CURRENT_TIMEFRAME.lower())
    regime_now, sideways_now = await get_market_regime_and_sideways(CURRENT_TIMEFRAME.lower())
    MARKET_REGIME = regime_now
    IS_SIDEWAYS_MARKET = sideways_now
    log_event(
        f"Autonomny APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · 0.786 + ZLTA/MODRY LEM + T3 + TP + Shadow + AI) spusteny | Stav: {STATE_FILE}",
        persist=True,
    )
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · 0.786 + ZLTA/MODRY LEM + T3) pripraveny!")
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
        log_event(f"Maximalny pocet paralelnych obchodov zmeneny na: {count}", persist=True)
        return JSONResponse({"status": "success", "max_parallel": count})
    return JSONResponse({"status": "error", "message": "Neplatna hodnota."})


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
        log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME}", persist=True)
        return JSONResponse({"status": "success", "tf": CURRENT_TIMEFRAME, "market_regime": regime_now})
    return JSONResponse({"status": "error", "message": "Neplatny casovy ramec."})


@app.post("/api/clear-logs")
async def api_clear_logs():
    global LAST_LOG_PRUNE_STR
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_LOG_PRUNE_STR = get_sk_time_str()
    log_event("Systemove logy precistene.", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/clear-trades-history")
async def api_clear_trades_history():
    """Vyčistí zaseknuté / staré otvorené obchody, Shadow pozície aj históriu obchodov."""
    async with trade_lock:
        cleared_active = len(ACTIVE_TRADES)
        cleared_shadow = len(SHADOW_TRADES)
        cleared_hist = len(CLOSED_TRADES_HISTORY)

        ACTIVE_TRADES.clear()
        SHADOW_TRADES.clear()
        CLOSED_TRADES_HISTORY.clear()
        SHADOW_STATS["total_trades"] = 0
        SHADOW_STATS["wins"] = 0
        SHADOW_STATS["losses"] = 0
        SHADOW_STATS["total_pnl"] = 0.0
        SHADOW_STATS["history"] = []
        save_persistent_data()

    log_event(
        f"VYCISTENE: odstranene zaseknute obchody ({cleared_active}), shadow ({cleared_shadow}) a historia obchodov ({cleared_hist}).",
        persist=True,
    )
    return JSONResponse({
        "status": "success",
        "cleared_active": cleared_active,
        "cleared_shadow": cleared_shadow,
        "cleared_history": cleared_hist,
    })


@app.post("/api/scan-top-gainers")
async def api_scan_top_gainers():
    gainers, best = await scan_top_gainers_ai(CURRENT_TIMEFRAME.lower())
    return JSONResponse({"status": "success", "top_gainers": gainers, "best_token": best})


@app.post("/api/update-strategy-settings")
async def update_strategy_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        p = await request.json()
        SETTINGS["t3_fast_len"] = max(1, min(100, int(p.get("t3_fast_len", SETTINGS["t3_fast_len"]))))
        SETTINGS["t3_slow_len"] = max(1, min(100, int(p.get("t3_slow_len", SETTINGS["t3_slow_len"]))))
        SETTINGS["t3_alpha"] = max(0.05, min(0.99, float(p.get("t3_alpha", SETTINGS["t3_alpha"]))))
        SETTINGS["forbid_red_ha_buy"] = bool(p.get("forbid_red_ha_buy", SETTINGS["forbid_red_ha_buy"]))
        SETTINGS["require_yellow_ha_buy"] = bool(p.get("require_yellow_ha_buy", SETTINGS["require_yellow_ha_buy"]))
        SETTINGS["require_yellow_blue_border"] = bool(p.get("require_yellow_blue_border", SETTINGS["require_yellow_blue_border"]))
        SETTINGS["require_t3_fast_flip_blue"] = bool(p.get("require_t3_fast_flip_blue", SETTINGS["require_t3_fast_flip_blue"]))
        SETTINGS["sell_on_blue_red_outline_candle"] = bool(p.get("sell_on_blue_red_outline_candle", SETTINGS["sell_on_blue_red_outline_candle"]))

        SETTINGS["fib_pivot_len"] = max(1, min(10, int(p.get("fib_pivot_len", SETTINGS["fib_pivot_len"]))))
        SETTINGS["fib_buy_level"] = max(0.1, min(1.0, float(p.get("fib_buy_level", SETTINGS["fib_buy_level"]))))
        SETTINGS["fib_tp_level"] = max(1.01, min(5.0, float(p.get("fib_tp_level", SETTINGS["fib_tp_level"]))))
        SETTINGS["fib_cross_tolerance_pct"] = max(0.05, min(5.0, float(p.get("fib_cross_tolerance_pct", SETTINGS["fib_cross_tolerance_pct"]))))
        SETTINGS["use_fixed_tp"] = bool(p.get("use_fixed_tp", SETTINGS["use_fixed_tp"]))
        SETTINGS["fixed_tp_pct"] = max(0.1, min(100.0, float(p.get("fixed_tp_pct", SETTINGS["fixed_tp_pct"]))))
        SETTINGS["require_fib_buy_cross"] = bool(p.get("require_fib_buy_cross", SETTINGS["require_fib_buy_cross"]))
        SETTINGS["require_next_buy_above_fib"] = bool(p.get("require_next_buy_above_fib", SETTINGS["require_next_buy_above_fib"]))
        SETTINGS["lock_at_fib_1272"] = bool(p.get("lock_at_fib_1272", SETTINGS["lock_at_fib_1272"]))

        SETTINGS["shadow_enabled"] = bool(p.get("shadow_enabled", SETTINGS["shadow_enabled"]))
        SETTINGS["ai_auto_focus_best_gainer"] = bool(p.get("ai_auto_focus_best_gainer", SETTINGS["ai_auto_focus_best_gainer"]))
        SETTINGS["ai_min_safety_score"] = max(10.0, min(99.0, float(p.get("ai_min_safety_score", SETTINGS["ai_min_safety_score"]))))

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
        log_event("Nastavenia Bjorgum, Fibonacci, TP, Shadow a AI aktualizovane.", persist=True)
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
            use_fixed_tp = bool(SETTINGS.get("use_fixed_tp", True))
            fixed_tp_pct = safe_float(SETTINGS.get("fixed_tp_pct"), 2.2)
            fixed_tp_price = current_price * (1.0 + (fixed_tp_pct / 100.0))
            use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", False))
            fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.5)
            fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None

            ACTIVE_TRADES[coin_upper] = {
                "entry_price": current_price,
                "current_price": current_price,
                "highest_price": current_price,
                "use_fixed_tp": use_fixed_tp,
                "fixed_tp_pct": fixed_tp_pct,
                "fixed_tp_price": fixed_tp_price,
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
    <title>APEX BJORGUM + FIBONACCI BOT v3</title>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-void: #02040a;
            --bg-panel: rgba(7, 12, 24, 0.88);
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
            --accent-amber: #f59e0b;
            --accent-cyan: #22d3ee;
            --accent-cyan-dim: rgba(34, 211, 238, 0.15);
            --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
            --font-mono: 'JetBrains Mono', monospace;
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
        .btn-active-pill { border-color: var(--accent-cyan) !important; color: var(--accent-cyan) !important; background: var(--accent-cyan-dim) !important; }
        .btn-clear { background: rgba(245, 158, 11, 0.16); border-color: rgba(245, 158, 11, 0.55); color: #fbbf24; font-weight: 700; }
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

        .two-col { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }
        .ai-banner {
            padding: 10px 14px; font-family: var(--font-mono); font-size: 0.72rem;
            background: rgba(34, 211, 238, 0.08); border-bottom: 1px solid var(--border-subtle);
            display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
        }
        .section-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
        .section-title { font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-secondary); font-family: var(--font-mono); }
        .table-scroll { max-height: 230px; overflow-y: auto; }
        table { width: 100%; border-collapse: collapse; text-align: left; font-family: var(--font-mono); font-size: 0.7rem; }
        th { color: var(--text-muted); padding: 9px 11px; border-bottom: 1px solid var(--border-subtle); font-size: 0.62rem; text-transform: uppercase; background: rgba(10, 17, 34, 0.96); position: sticky; top: 0; }
        td { padding: 9px 11px; border-bottom: 1px solid rgba(56, 189, 248, 0.08); }
        .logs-box { padding: 11px 14px; height: 210px; overflow-y: auto; font-family: var(--font-mono); font-size: 0.69rem; color: var(--text-secondary); display: flex; flex-direction: column; gap: 4px; }
        .text-green { color: var(--accent-emerald); font-weight: 700; }
        .text-red { color: var(--accent-crimson); font-weight: 700; }
        .text-yellow { color: var(--accent-amber); font-weight: 700; }
        .text-cyan { color: var(--accent-cyan); font-weight: 700; }
        .toast-container { position: fixed; right: 18px; bottom: 18px; display: flex; flex-direction: column; gap: 8px; z-index: 1000; }
        .toast { background: #091226; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); font-size: 0.68rem; padding: 9px 13px; border-radius: 6px; }
        @media (max-width: 1100px) { .settings-grid, .stats-grid, .two-col { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 680px) { .settings-grid, .stats-grid, .two-col { grid-template-columns: 1fr; } }
    </style>
</head>
<body>
    <div class="container">
        <header class="quantum-panel desk-header">
            <div class="header-top">
                <div class="brand">
                    <h1>APEX BJORGUM + FIBONACCI BOT v3</h1>
                    <div class="telemetry-strip">
                        <span>Zostatok: <b id="header-balance" class="telemetry-val">-- USDC</b></span>
                        <span>TF: <b id="header-tf" class="telemetry-val">{{ CURRENT_TIMEFRAME }}</b></span>
                        <span>TP: <b id="header-tp" class="telemetry-val-cyan">{{ SETTINGS.fixed_tp_pct }}%</b></span>
                        <span>Shadow: <b id="header-shadow" class="telemetry-val">{{ 'ON' if SETTINGS.shadow_enabled else 'OFF' }}</b></span>
                    </div>
                </div>
                <div class="header-actions">
                    <div class="custom-buy-box">
                        <input type="text" id="custom-coin" class="custom-buy-input" placeholder="SOL">
                        <button class="btn btn-on btn-mini" onclick="manualBuyCustom()">BUY</button>
                    </div>
                    <button class="btn btn-clear" onclick="clearTradesAndHistory()">VYCISTIT (OBCHOD + HISTORIA)</button>
                    <button class="btn" onclick="scanTopGainers()">AI TOP GAINERS</button>
                    <button id="compounding-btn" class="btn {% if SETTINGS.compounding_enabled %}btn-active-pill{% endif %}" onclick="toggleCompounding()">COMPOUND: {% if SETTINGS.compounding_enabled %}ON{% else %}OFF{% endif %}</button>
                    <button id="bot-btn" class="btn {% if IS_BOT_ACTIVE %}btn-on{% else %}btn-off{% endif %}" onclick="toggleBot()">{% if IS_BOT_ACTIVE %}ACTIVE{% else %}PAUSED{% endif %}</button>
                    <button id="sell-btn" class="btn btn-sell" onclick="sellNow()" disabled>SELL ALL</button>
                </div>
            </div>
            <div class="control-ribbon">
                <div class="ribbon-group">
                    <span class="ribbon-label">TF</span>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '5M' %}btn-active-pill{% endif %}" data-tf="5m" onclick="setTf('5m')">5M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '15M' %}btn-active-pill{% endif %}" data-tf="15m" onclick="setTf('15m')">15M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '30M' %}btn-active-pill{% endif %}" data-tf="30m" onclick="setTf('30m')">30M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '1H' %}btn-active-pill{% endif %}" data-tf="1h" onclick="setTf('1h')">1H</button>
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
                    <button class="budget-btn btn btn-mini {% if SETTINGS.max_budget_cap|int == 5000 %}btn-active-pill{% endif %}" data-val="5000" onclick="setBudget(5000)">5K</button>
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
            <div class="quantum-panel stat-card"><div class="stat-label">Shadow PnL</div><div class="stat-value" id="stat-shadow-pnl">+0.00 $</div><div class="stat-sub" id="stat-shadow-sub">Imaginárny mód (0W / 0L)</div></div>
            <div class="quantum-panel stat-card"><div class="stat-label">Net PnL</div><div class="stat-value" id="stat-pnl">+0.00 $</div><div class="stat-sub" id="stat-pnl-sub">Hruby: +0.00 $ | Poplatky: -0.00 $</div></div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Pravidlo nákupu (0.786 + žltá sviečka s modrým lemom + T3 červená-&gt;modrá), TP, Shadow &amp; AI</span></div>
            <div class="quantum-panel settings-panel">
                <div class="settings-grid">
                    <div class="settings-group">
                        <div class="settings-group-title">1. T3 Fast &amp; Žltá sviečka s modrým lemom</div>
                        <div class="setting-row"><label for="s-t3-fast">T3 Fast dlzka</label><input type="number" id="s-t3-fast" class="setting-input" value="{{ SETTINGS.t3_fast_len }}"></div>
                        <div class="setting-row"><label for="s-t3-slow">T3 Slow dlzka</label><input type="number" id="s-t3-slow" class="setting-input" value="{{ SETTINGS.t3_slow_len }}"></div>
                        <div class="setting-row"><label for="s-t3-alpha">T3 Alpha</label><input type="number" id="s-t3-alpha" class="setting-input" step="0.05" value="{{ SETTINGS.t3_alpha }}"></div>
                        <div class="setting-row"><label for="s-t3-flip">T3 zmena cervena -&gt; modra</label><input type="checkbox" id="s-t3-flip" class="setting-checkbox" {% if SETTINGS.require_t3_fast_flip_blue %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ha-yellow">Zlta sviecka vstup</label><input type="checkbox" id="s-ha-yellow" class="setting-checkbox" {% if SETTINGS.require_yellow_ha_buy %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-yellow-blue">Modre ohranicenie zltej sviecky</label><input type="checkbox" id="s-yellow-blue" class="setting-checkbox" {% if SETTINGS.require_yellow_blue_border %}checked{% endif %}></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">2. Pretinanie 0.786 &amp; Nastaviteľný TP</div>
                        <div class="setting-row"><label for="s-fib-buy">Fib hladina vstupu</label><input type="number" id="s-fib-buy" class="setting-input" step="0.001" value="{{ SETTINGS.fib_buy_level }}"></div>
                        <div class="setting-row"><label for="s-fib-tol">Tolerancia pri 0.786 (%)</label><input type="number" id="s-fib-tol" class="setting-input" step="0.05" value="{{ SETTINGS.fib_cross_tolerance_pct }}"></div>
                        <div class="setting-row"><label for="s-use-tp">Pouzit nastaveny TP (%)</label><input type="checkbox" id="s-use-tp" class="setting-checkbox" {% if SETTINGS.use_fixed_tp %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-tp-pct">Take Profit TP (%)</label><input type="number" id="s-tp-pct" class="setting-input" step="0.1" value="{{ SETTINGS.fixed_tp_pct }}"></div>
                        <div class="setting-row"><label for="s-fib-cross">Vyzadovat pretinanie 0.786</label><input type="checkbox" id="s-fib-cross" class="setting-checkbox" {% if SETTINGS.require_fib_buy_cross %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-lock-1272">Uzamknut na Fib 1.272 + TTP</label><input type="checkbox" id="s-lock-1272" class="setting-checkbox" {% if SETTINGS.lock_at_fib_1272 %}checked{% endif %}></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">3. Shadow (Imaginárny) &amp; AI Top Gainer</div>
                        <div class="setting-row"><label for="s-shadow">Shadow (imaginarny) rezim</label><input type="checkbox" id="s-shadow" class="setting-checkbox" {% if SETTINGS.shadow_enabled %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ai-auto">AI auto-zaradenie najistejsieho</label><input type="checkbox" id="s-ai-auto" class="setting-checkbox" {% if SETTINGS.ai_auto_focus_best_gainer %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ai-safe">Min. AI bezpecnost (0-99)</label><input type="number" id="s-ai-safe" class="setting-input" step="1" value="{{ SETTINGS.ai_min_safety_score }}"></div>
                        <div class="setting-row"><label for="s-sell-blue-red">Predaj pri modrej + cerv. obrys</label><input type="checkbox" id="s-sell-blue-red" class="setting-checkbox" {% if SETTINGS.sell_on_blue_red_outline_candle %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-use-ttp">Trailing TP zapnuty</label><input type="checkbox" id="s-use-ttp" class="setting-checkbox" {% if SETTINGS.use_trailing_tp %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ttp-cb">TTP callback (%)</label><input type="number" id="s-ttp-cb" class="setting-input" step="0.05" value="{{ SETTINGS.ttp_callback_pct }}"></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">4. SL, Trailing, Anti-Top &amp; Poplatky</div>
                        <div class="setting-row"><label for="s-use-sl">Fixny SL zapnuty</label><input type="checkbox" id="s-use-sl" class="setting-checkbox" {% if SETTINGS.use_fixed_sl %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-sl-pct">Fixny SL (%)</label><input type="number" id="s-sl-pct" class="setting-input" step="0.1" value="{{ SETTINGS.fixed_sl_pct }}"></div>
                        <div class="setting-row"><label for="s-use-ts">Trailing Stop zapnuty</label><input type="checkbox" id="s-use-ts" class="setting-checkbox" {% if SETTINGS.use_trailing %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ts-pct">Trailing Stop (%)</label><input type="number" id="s-ts-pct" class="setting-input" step="0.1" value="{{ SETTINGS.trail_pct }}"></div>
                        <div class="setting-row"><label for="s-anti-top">Ochrana proti nakupu na vrchole</label><input type="checkbox" id="s-anti-top" class="setting-checkbox" {% if SETTINGS.use_anti_top %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-sim-fees">Simulovat poplatky</label><input type="checkbox" id="s-sim-fees" class="setting-checkbox" {% if SETTINGS.simulate_fees %}checked{% endif %}></div>
                    </div>
                </div>
                <div class="settings-footer">
                    <span id="settings-status" class="text-green mono">Pripravene.</span>
                    <button class="btn btn-on" onclick="saveStrategySettings()">ULOZIT NASTAVENIA</button>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Aktivne pozicie &amp; Shadow (Imaginárne) pozície</span></div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Typ</th><th>Par</th><th>Vstup</th><th>Aktualna</th><th>TP / Fib 1.272</th><th>PnL</th><th>Akcia</th></tr></thead>
                    <tbody id="active-trades-body"><tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr></tbody>
                </table>
            </div>
        </section>

        <section class="two-col">
            <div>
                <div class="section-header"><span class="section-title">OKX Spot Top Gainer Scanner + AI výber</span></div>
                <div class="quantum-panel">
                    <div id="ai-best-banner" class="ai-banner"><span>AI vyhodnocuje najlepší a najistejší token...</span></div>
                    <div class="table-scroll">
                        <table>
                            <thead><tr><th>Token</th><th>24h %</th><th>AI</th><th>Bezpecnost</th><th>Poznamka</th></tr></thead>
                            <tbody id="top-gainers-body"><tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:14px;">Nacitavam Top Gainers...</td></tr></tbody>
                        </table>
                    </div>
                </div>
            </div>

            <div>
                <div class="section-header">
                    <span class="section-title">Skener parov (0.786 + ZLTA/MODRY LEM + T3)</span>
                </div>
                <div class="quantum-panel table-scroll" style="max-height:274px;">
                    <table>
                        <thead><tr><th>Par</th><th>Cena</th><th>Fib 0.786</th><th>HA Stav</th><th>Signal</th></tr></thead>
                        <tbody id="scanner-body"><tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">Nacitavam data...</td></tr></tbody>
                    </table>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Historia obchodov</span>
                <button class="btn btn-clear btn-mini" onclick="clearTradesAndHistory()">VYCISTIT OBCHODY &amp; HISTORIJU</button>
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
        async function toggleCompounding() { const js = await postApi("/api/toggle-compounding"); if (js.status === "success") { showToast("COMPOUND: " + (js.compounding_enabled ? "ON" : "OFF")); refreshStatus(); } }
        async function setTf(tf) { const js = await postApi("/api/set-tf/" + tf); if (js.status === "success") { showToast("TF: " + js.tf); refreshStatus(); } }
        async function setParallel(n) { const js = await postApi("/api/set-parallel/" + n); if (js.status === "success") { showToast("Paralelne: " + n + "x"); refreshStatus(); } }
        async function setBudget(a) { const js = await postApi("/api/set-budget/" + a); if (js.status === "success") { showToast("Rozpocet: " + a); refreshStatus(); } }
        async function sellNow() { const js = await postApi("/api/sell-now"); if (js.status === "success") { showToast("Predane: " + (js.sold || []).join(", ")); refreshStatus(); } }
        async function sellSingleCoin(c) { const js = await postApi("/api/sell-coin/" + c); if (js.status === "success") { showToast("Predane: " + js.sold); refreshStatus(); } }
        async function clearLogs() { await postApi("/api/clear-logs"); refreshStatus(); }
        async function clearTradesAndHistory() {
            const js = await postApi("/api/clear-trades-history");
            if (js.status === "success") {
                showToast("Vycistene: obchody=" + js.cleared_active + ", shadow=" + js.cleared_shadow + ", historia=" + js.cleared_history);
                refreshStatus();
            }
        }
        async function scanTopGainers() {
            const js = await postApi("/api/scan-top-gainers");
            if (js.status === "success") {
                showToast("AI Top Gainer sken dokonceny.");
                refreshStatus();
            }
        }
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
                require_yellow_ha_buy: document.getElementById("s-ha-yellow").checked,
                require_yellow_blue_border: document.getElementById("s-yellow-blue").checked,
                fib_buy_level: parseFloat(document.getElementById("s-fib-buy").value),
                fib_cross_tolerance_pct: parseFloat(document.getElementById("s-fib-tol").value),
                use_fixed_tp: document.getElementById("s-use-tp").checked,
                fixed_tp_pct: parseFloat(document.getElementById("s-tp-pct").value),
                require_fib_buy_cross: document.getElementById("s-fib-cross").checked,
                lock_at_fib_1272: document.getElementById("s-lock-1272").checked,
                shadow_enabled: document.getElementById("s-shadow").checked,
                ai_auto_focus_best_gainer: document.getElementById("s-ai-auto").checked,
                ai_min_safety_score: parseFloat(document.getElementById("s-ai-safe").value),
                sell_on_blue_red_outline_candle: document.getElementById("s-sell-blue-red").checked,
                use_trailing_tp: document.getElementById("s-use-ttp").checked,
                ttp_callback_pct: parseFloat(document.getElementById("s-ttp-cb").value),
                use_fixed_sl: document.getElementById("s-use-sl").checked,
                fixed_sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                use_trailing: document.getElementById("s-use-ts").checked,
                trail_pct: parseFloat(document.getElementById("s-ts-pct").value),
                use_anti_top: document.getElementById("s-anti-top").checked,
                simulate_fees: document.getElementById("s-sim-fees").checked,
            };
            const r = await fetch("/api/update-strategy-settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const js = await r.json();
            if (js.status === "success") {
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
                document.getElementById("header-balance").textContent = Number(d.balance || 0).toFixed(2) + " " + (d.balance_ccy || "USDC");
                document.getElementById("header-tf").textContent = d.tf || "15M";
                document.getElementById("header-tp").textContent = Number(d.settings?.fixed_tp_pct || 2.2).toFixed(1) + "%";
                document.getElementById("header-shadow").textContent = d.settings?.shadow_enabled ? "ON" : "OFF";
                document.getElementById("current-stage").textContent = d.current_stage || "";
                document.getElementById("last-update-tag").textContent = "Aktualizacia: " + (d.server_time || "--:--:--");

                const st = d.stats || {};
                document.getElementById("stat-winrate").textContent = Number(st.win_rate || 0).toFixed(1) + "%";
                document.getElementById("stat-trades").textContent = String(st.total_trades || 0);
                const netPnl = Number(st.total_pnl || 0);
                const pnlEl = document.getElementById("stat-pnl");
                pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                pnlEl.className = "stat-value " + (netPnl >= 0 ? "text-green" : "text-red");
                document.getElementById("stat-pnl-sub").textContent = "Hruby: " + Number(st.gross_pnl || 0).toFixed(2) + " $ | Poplatky: -" + Number(st.total_fees || 0).toFixed(2) + " $";

                const shSt = d.shadow_stats || {};
                const shPnl = Number(shSt.total_pnl || 0);
                const shEl = document.getElementById("stat-shadow-pnl");
                shEl.textContent = (shPnl >= 0 ? "+" : "") + shPnl.toFixed(2) + " $";
                shEl.className = "stat-value " + (shPnl >= 0 ? "text-cyan" : "text-red");
                document.getElementById("stat-shadow-sub").textContent = "Shadow (" + (shSt.wins || 0) + "W / " + (shSt.losses || 0) + "L)";

                const act = d.active_trades || {};
                const shTrades = d.shadow_trades || {};
                const keys = Object.keys(act);
                const shKeys = Object.keys(shTrades);
                document.getElementById("sell-btn").disabled = keys.length === 0;
                const actBody = document.getElementById("active-trades-body");

                let rowsHtml = "";
                keys.forEach((c) => {
                    const t = act[c];
                    const p = Number(t.live_pnl_pct || 0);
                    const u = Number(t.live_pnl_usdc || 0);
                    const cls = u >= 0 ? "text-green" : "text-red";
                    const tpTxt = t.use_fixed_tp && t.fixed_tp_price ? "TP +" + Number(t.fixed_tp_pct).toFixed(1) + "% (" + Number(t.fixed_tp_price).toFixed(4) + ")" : (t.fib_tp_level ? Number(t.fib_tp_level).toFixed(4) : "--");
                    rowsHtml += "<tr><td class='text-green'>REAL</td><td><b>" + t.market_pair + "</b></td><td>" + Number(t.entry_price).toFixed(4) + "</td><td>" + Number(t.current_price).toFixed(4) + "</td><td>" + tpTxt + "</td><td class='" + cls + "'>" + (u >= 0 ? "+" : "") + p.toFixed(2) + "% (" + (u >= 0 ? "+" : "") + u.toFixed(2) + " $)</td><td><button class='btn btn-mini btn-sell' onclick='sellSingleCoin(\"" + c + "\")'>SELL</button></td></tr>";
                });
                shKeys.forEach((c) => {
                    const s = shTrades[c];
                    const p = Number(s.live_pnl_pct || 0);
                    const u = Number(s.live_pnl_usdc || 0);
                    const cls = u >= 0 ? "text-cyan" : "text-red";
                    rowsHtml += "<tr><td class='text-cyan'>SHADOW</td><td><b>" + s.market_pair + "</b></td><td>" + Number(s.entry_price).toFixed(4) + "</td><td>" + Number(s.current_price).toFixed(4) + "</td><td>TP: " + Number(s.tp_price || 0).toFixed(4) + "</td><td class='" + cls + "'>" + (u >= 0 ? "+" : "") + p.toFixed(2) + "% (" + (u >= 0 ? "+" : "") + u.toFixed(2) + " $)</td><td><span class='text-muted'>IMAGINARNY</span></td></tr>";
                });
                if (!rowsHtml) {
                    actBody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>';
                } else {
                    actBody.innerHTML = rowsHtml;
                }

                const best = d.ai_best_token;
                const bestBanner = document.getElementById("ai-best-banner");
                if (best) {
                    bestBanner.innerHTML = "<div><b>AI Najlepší a najistejší token:</b> <span class='text-cyan'>" + best.symbol + "</span> (+" + best.chg_24h_pct + "%) · AI: <b>" + best.ai_score + "</b> · Bezpečnosť: <b>" + best.safety_score + "</b></div><span class='text-muted'>" + best.note + "</span>";
                }

                const gList = d.top_gainers || [];
                const gBody = document.getElementById("top-gainers-body");
                if (gList.length) {
                    gBody.innerHTML = gList.map((g) => "<tr><td><b>" + g.symbol + "</b></td><td class='text-green'>+" + Number(g.chg_24h_pct).toFixed(2) + "%</td><td><b>" + g.ai_score + "</b></td><td class='text-cyan'>" + g.safety_score + "</td><td>" + g.note + "</td></tr>").join("");
                }

                const sc = d.scanner || {};
                const scKeys = Object.keys(sc);
                const scBody = document.getElementById("scanner-body");
                if (scKeys.length) {
                    scBody.innerHTML = scKeys.map((c) => {
                        const x = sc[c];
                        const sigCls = x.signal === "BUY" ? "text-green" : (x.signal === "SELL" ? "text-red" : "text-cyan");
                        return "<tr><td><b>" + x.symbol + "</b></td><td>" + Number(x.price || 0).toFixed(4) + "</td><td>" + Number(x.fib_0786 || 0).toFixed(4) + "</td><td>" + (x.ha_state || "--") + "</td><td class='" + sigCls + "'>" + (x.exec_signal || x.signal) + "</td></tr>";
                    }).join("");
                }

                const hist = d.history || [];
                const hBody = document.getElementById("history-body");
                if (!hist.length) {
                    hBody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete obchody.</td></tr>';
                } else {
                    hBody.innerHTML = hist.slice(0, 30).map((h) => {
                        const u = Number(h.pnl_usdc || 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        return "<tr><td>" + h.time + "</td><td><b>" + h.symbol + "</b></td><td>" + h.reason + "</td><td class='" + cls + "'>" + (u >= 0 ? "+" : "") + Number(h.pnl_pct || 0).toFixed(2) + "% (" + (u >= 0 ? "+" : "") + u.toFixed(2) + " $)</td><td>-" + Number(h.fee_usdc || 0).toFixed(2) + " $</td></tr>";
                    }).join("");
                }

                const logs = d.logs || [];
                const lBox = document.getElementById("logs-container");
                if (logs.length) lBox.innerHTML = logs.slice(0, 80).map((l) => "<div>" + l + "</div>").join("");
            } catch (_) {}
        }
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
        "shadow_stats": SHADOW_STATS,
        "shadow_trades": SHADOW_TRADES,
        "top_gainers": TOP_GAINERS_AI,
        "ai_best_token": AI_BEST_GAIN_TOKEN,
        "settings": get_strategy_settings_dict(),
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:80],
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
