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
OKX_API_KEY = os.getenv("OKX_API_KEY", "").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "").strip()

# --- TELEGRAM ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

_env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
OKX_DEMO_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or "www.okx.com" in _env_demo_url) else _env_demo_url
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
        return "/var/data/bjorgum_tsi_rsi_state.json"
    except Exception:
        return "bjorgum_tsi_rsi_state.json"


STATE_FILE = _resolve_state_file_path()
LOG_RETENTION_SEC = 2 * 3600
BALANCE_CACHE_TTL_SEC = 15.0
_BALANCE_429_BACKOFF_UNTIL = 0.0

ALLOWED_TIMEFRAMES = ["3m", "5m", "8m", "10m", "15m", "20m", "30m", "45m", "1h", "2h", "4h"]
ALLOWED_BUDGET_CAPS = [500, 1000, 2000, 3000, 5000, 10000]

EXCLUDED_SYMBOLS = {
    "BTC-USDC", "ETH-USDC",
    "USDT-USDC", "DAI-USDC", "FDUSD-USDC",
}
DEMO_REJECTED_COOLDOWN: dict[str, float] = {}
DEMO_REJECTED_COOLDOWN_SEC = 1800.0

# --- GLOBALNY STAV ---
IS_BOT_ACTIVE = True
CURRENT_TIMEFRAME = "15M"
CURRENT_STAGE = "STAV: Bot bezi (Cista logika Bjorgum TSI + RSI)..."
LAST_BALANCE_ERROR_LOG_TS = 0.0
LAST_BLOCK_LOG_TS: dict[str, float] = {}
ACTIVE_BALANCE_CCY = "USDC"
_BALANCE_CACHE: dict[str, tuple[float, float, str]] = {}

INITIAL_TOP_SYMBOLS = [
    "SOL-USDC", "SUI-USDC", "DOGE-USDC", "ADA-USDC",
    "AVAX-USDC", "LINK-USDC", "TON-USDC", "NEAR-USDC",
    "APT-USDC", "TRX-USDC", "LTC-USDC", "AAVE-USDC",
    "UNI-USDC", "POL-USDC", "TIA-USDC",
]
TOP_LIQUID_SYMBOLS: list[str] = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS]

ACTIVE_TRADES: dict[str, dict] = {}
LAST_TRADE_TIME: dict[str, float] = {}
CLOSED_TRADES_HISTORY: list[dict] = []
MARKET_SCANNER_CACHE: dict[str, dict] = {}
SYSTEM_LOG_ENTRIES: list[dict] = []
SYSTEM_LOGS: list[str] = []
trade_lock = asyncio.Lock()

# Ciste nastavenia presne podla Bjorgum TSI + RSI logiky
SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "reentry_cooldown_sec": 120,
    "tsi_long": 25,
    "tsi_short": 13,
    "tsi_signal": 13,
    "rsi_len": 14,
    "rsi_threshold": 50.0,
    "require_cross_entry": False,  # False = (tsi > tsl and rsi > 50); True = vyzaduje aj crossover TSI/RSI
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


def _prune_old_logs(now_ts: float | None = None):
    ref_ts = time.time() if now_ts is None else now_ts
    cutoff_2h = ref_ts - LOG_RETENTION_SEC
    SYSTEM_LOG_ENTRIES[:] = [
        entry for entry in SYSTEM_LOG_ENTRIES
        if safe_float(entry.get("ts"), 0.0) >= cutoff_2h
    ]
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
        }
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception:
        pass


def load_persistent_data():
    global SETTINGS, ACTIVE_TRADES, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOGS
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
    SYSTEM_LOG_ENTRIES.insert(0, {"ts": now_ts, "time": ts, "message": msg, "line": line})
    if len(SYSTEM_LOG_ENTRIES) > 500:
        del SYSTEM_LOG_ENTRIES[500:]
    _prune_old_logs(now_ts)
    print(line, flush=True)
    if persist:
        save_persistent_data()


def log_block_throttled(symbol: str, reason: str, cooldown_sec: float = 180.0):
    key = f"{symbol}:{reason}"
    now_ts = time.time()
    if now_ts - LAST_BLOCK_LOG_TS.get(key, 0.0) >= cooldown_sec:
        LAST_BLOCK_LOG_TS[key] = now_ts
        log_event(f"Signal {symbol} [{CURRENT_TIMEFRAME}] caka: {reason}")


def send_telegram_msg(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:
        pass


# --- INDIKATORY: EMA, RSI, TSI (presne podla logiky TSI + RSI) ---

def calc_ema_series(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    length = max(1, int(length))
    alpha = 2.0 / (length + 1.0)
    ema = [values[0]]
    for val in values[1:]:
        ema.append(val * alpha + ema[-1] * (1.0 - alpha))
    return ema


def calc_rsi_series(closes: list[float], length: int = 14) -> list[float]:
    n = len(closes)
    if n == 0:
        return []
    length = max(1, int(length))
    rsi = [50.0] * n
    if n <= length:
        return rsi

    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        gains[i] = max(diff, 0.0)
        losses[i] = max(-diff, 0.0)

    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length
    if avg_loss == 0.0:
        rsi[length] = 100.0 if avg_gain > 0 else 50.0
    else:
        rs = avg_gain / avg_loss
        rsi[length] = 100.0 - (100.0 / (1.0 + rs))

    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
        if avg_loss == 0.0:
            rsi[i] = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi[i] = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def calc_tsi_series(closes: list[float], short_len: int = 13, long_len: int = 25, signal_len: int = 13) -> tuple[list[float], list[float]]:
    n = len(closes)
    if n == 0:
        return [], []
    mom = [0.0] * n
    abs_mom = [0.0] * n
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        mom[i] = d
        abs_mom[i] = abs(d)

    # Double smoothed momentum / double smoothed abs momentum (ako Pine ta.tsi)
    mom_s1 = calc_ema_series(mom, long_len)
    mom_s2 = calc_ema_series(mom_s1, short_len)

    abs_s1 = calc_ema_series(abs_mom, long_len)
    abs_s2 = calc_ema_series(abs_s1, short_len)

    tsi = []
    for i in range(n):
        denom = abs_s2[i]
        val = 100.0 * (mom_s2[i] / denom) if abs(denom) > 1e-12 else 0.0
        tsi.append(val)

    tsl = calc_ema_series(tsi, signal_len)
    return tsi, tsl


def _crossover(series_a: list[float], series_b: list[float], idx: int) -> bool:
    if idx < 1:
        return False
    return (series_a[idx - 1] <= series_b[idx - 1]) and (series_a[idx] > series_b[idx])


def _crossunder(series_a: list[float], series_b: list[float], idx: int) -> bool:
    if idx < 1:
        return False
    return (series_a[idx - 1] >= series_b[idx - 1]) and (series_a[idx] < series_b[idx])


def _cross_scalar_up(series: list[float], level: float, idx: int) -> bool:
    if idx < 1:
        return False
    return (series[idx - 1] <= level) and (series[idx] > level)


def _cross_scalar_down(series: list[float], level: float, idx: int) -> bool:
    if idx < 1:
        return False
    return (series[idx - 1] >= level) and (series[idx] < level)


# --- OKX HTTP & ACCOUNT ---

def _http_get_json_sync(url: str, headers: dict | None = None) -> dict:
    try:
        req_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json, text/plain, */*",
        }
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"code": str(e.code), "msg": f"HTTP {e.code} {e.reason}", "data": []}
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
        first_c, last_c = chunk[0], chunk[-1]
        o_val = safe_float(first_c[1])
        h_val = max(safe_float(c[2]) for c in chunk)
        l_val = min(safe_float(c[3]) for c in chunk)
        c_val = safe_float(last_c[4])
        v_val = sum(safe_float(c[5]) for c in chunk)
        grouped.append([
            str(first_c[0]),
            f"{o_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{h_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{l_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{c_val:.8f}".rstrip("0").rstrip(".") or "0",
            f"{v_val:.8f}".rstrip("0").rstrip(".") or "0",
            "0", "0",
            str(last_c[8]) if len(last_c) > 8 else "1",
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
    sig = hmac.new(OKX_SECRET.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "OK-ACCESS-KEY": OKX_API_KEY,
        "OK-ACCESS-SIGN": base64.b64encode(sig).decode("utf-8"),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": OKX_PASSPHRASE,
    }
    if OKX_SIMULATED == "1":
        headers["x-simulated-trading"] = "1"
    return headers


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
        return {"code": str(e.code), "msg": f"[{target_base}] HTTP {e.code} {e.reason}", "data": []}
    except Exception as e:
        return {"code": "-1", "msg": f"[{target_base}] {e}", "data": []}


def okx_request_sync(method: str, request_path: str, body: str = "") -> dict:
    if not OKX_API_KEY or not OKX_SECRET or not OKX_PASSPHRASE:
        return {"code": "-1", "msg": "Chybaju OKX API kluce", "data": []}
    primary_base = OKX_DEMO_BASE_URL or "https://eea.okx.com"
    first_res = _okx_single_base_request_sync(primary_base, method, request_path, body)
    if first_res.get("code") == "0":
        return first_res
    for fb in [b for b in ["https://www.okx.com", "https://eea.okx.com"] if b.rstrip("/") != primary_base.rstrip("/")]:
        fb_res = _okx_single_base_request_sync(fb, method, request_path, body)
        if fb_res.get("code") == "0":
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
                    if item_ccy:
                        best_val = max(
                            safe_float(item.get("availBal"), 0.0),
                            safe_float(item.get("cashBal"), 0.0),
                            safe_float(item.get("eq"), 0.0),
                        )
                        if best_val > balances_by_ccy.get(item_ccy, 0.0):
                            balances_by_ccy[item_ccy] = best_val
            for cand_ccy in [preferred, "USDC", "USDT"]:
                if balances_by_ccy.get(cand_ccy, 0.0) > 0:
                    ACTIVE_BALANCE_CCY = cand_ccy
                    val = balances_by_ccy[cand_ccy]
                    _BALANCE_CACHE[preferred] = (now_ts, val, ACTIVE_BALANCE_CCY)
                    return val
            ACTIVE_BALANCE_CCY = preferred
            _BALANCE_CACHE[preferred] = (now_ts, 0.0, ACTIVE_BALANCE_CCY)
            return 0.0
        if str(res.get("code")) in {"429", "503", "50013"}:
            _BALANCE_429_BACKOFF_UNTIL = now_ts + 25.0
            if cached is not None:
                return cached[1]
        if now_ts - LAST_BALANCE_ERROR_LOG_TS >= 300:
            LAST_BALANCE_ERROR_LOG_TS = now_ts
            log_event(f"OKX zostatok chyba: {res.get('msg')}")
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
            return max(1e-8, safe_float(d.get("lotSz"), 0.01)), max(1e-8, safe_float(d.get("minSz"), 0.01))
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


def record_closed_trade(symbol: str, pnl_pct: float, pnl_usdc: float, reason: str, gross_pnl_pct: float, gross_pnl_usdc: float, fee_usdc: float):
    CLOSED_TRADES_HISTORY.insert(0, {
        "time": get_sk_time_str(),
        "symbol": symbol,
        "pnl_pct": round(pnl_pct, 2),
        "pnl_usdc": round(pnl_usdc, 2),
        "gross_pnl_pct": round(gross_pnl_pct, 2),
        "gross_pnl_usdc": round(gross_pnl_usdc, 2),
        "fee_usdc": round(fee_usdc, 4),
        "reason": reason,
    })
    if len(CLOSED_TRADES_HISTORY) > 200:
        del CLOSED_TRADES_HISTORY[200:]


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
    except Exception as e:
        log_event(f"Chyba pri aktualizacii top symbolov: {e}")


async def update_top_liquid_symbols():
    await asyncio.to_thread(update_top_liquid_symbols_sync)


# --- CISTA LOGIKA NAKUPU A PREDAJA (TSI + RSI z Bjorgum skriptu) ---

def evaluate_tsi_rsi_logic_sync(symbol: str, bar_tf: str = "15m") -> dict:
    """
    Cista logika nakupu a predaja podla Bjorgum skriptu (TSI + RSI):
      - Nakup:  tsi > tsl a zaroven rsi > 50 (volitelne aj crossover)
      - Predaj: tsi < tsl a zaroven rsi < 50 (volitelne aj crossunder)
    Vsetky ostatne pravidla z povodneho kodu su vynechane.
    """
    coin_key = symbol.split("-")[0]
    try:
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=200")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 30:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol, "price": 0.0, "tsi": 0.0, "tsl": 0.0, "rsi": 50.0,
                "status_color": "muted", "signal": "CHYBA DAT",
            }
            return {"buy": False, "sell": False, "sell_reason": "", "price": 0.0}

        # Pouzivame uzavrete sviecky (bez aktualne sa tvoriacej [-1]), aby signaly nepreblikovali
        candles = list(reversed(res["data"]))[:-1]
        closes = [safe_float(c[4]) for c in candles if safe_float(c[4]) > 0]
        if len(closes) < 28:
            return {"buy": False, "sell": False, "sell_reason": "", "price": 0.0}

        short_len = max(1, int(SETTINGS.get("tsi_short", 13)))
        long_len = max(2, int(SETTINGS.get("tsi_long", 25)))
        signal_len = max(1, int(SETTINGS.get("tsi_signal", 13)))
        rsi_len = max(1, int(SETTINGS.get("rsi_len", 14)))
        rsi_mid = safe_float(SETTINGS.get("rsi_threshold"), 50.0)
        require_cross = bool(SETTINGS.get("require_cross_entry", False))

        tsi, tsl = calc_tsi_series(closes, short_len=short_len, long_len=long_len, signal_len=signal_len)
        rsi = calc_rsi_series(closes, length=rsi_len)

        idx = len(closes) - 1
        cur_price = closes[idx]
        cur_tsi = tsi[idx]
        cur_tsl = tsl[idx]
        cur_rsi = rsi[idx]

        # Zakladne podmienky zo skriptu:
        # buy  = tsi > tsl and rsi > 50
        # sell = tsi < tsl and rsi < 50
        base_buy = (cur_tsi > cur_tsl) and (cur_rsi > rsi_mid)
        base_sell = (cur_tsi < cur_tsl) and (cur_rsi < rsi_mid)

        if require_cross:
            cross_buy = _crossover(tsi, tsl, idx) or _cross_scalar_up(rsi, rsi_mid, idx)
            cross_sell = _crossunder(tsi, tsl, idx) or _cross_scalar_down(rsi, rsi_mid, idx)
            buy_signal = base_buy and cross_buy
            sell_signal = base_sell and cross_sell
        else:
            buy_signal = base_buy
            sell_signal = base_sell

        if sell_signal:
            sig_label = "SELL (TSI < TSL & RSI < 50)"
            color_code = "red"
        elif buy_signal:
            sig_label = "BUY (TSI > TSL & RSI > 50)"
            color_code = "green"
        else:
            sig_label = "WAIT"
            color_code = "muted"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(cur_price, 5),
            "tsi": round(cur_tsi, 2),
            "tsl": round(cur_tsl, 2),
            "rsi": round(cur_rsi, 1),
            "status_color": color_code,
            "signal": sig_label,
        }

        return {
            "buy": buy_signal,
            "sell": sell_signal,
            "sell_reason": "TSI < TSL a RSI < 50" if sell_signal else "",
            "price": cur_price,
        }
    except Exception as e:
        log_event(f"Chyba pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "price": 0.0}


async def evaluate_tsi_rsi_logic(symbol: str, bar_tf: str = "15m") -> dict:
    return await asyncio.to_thread(evaluate_tsi_rsi_logic_sync, symbol, bar_tf)


async def execute_autonomous_buy(okx_symbol: str):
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
        allocated = free_capital / max(1, max_allowed)
        safe_budget = min(allocated * 0.98, allocated if SETTINGS.get("compounding_enabled", False) else budget_cap)
        if safe_budget < 5.0:
            log_event(f"Nedostatok prostriedkov: {free_capital:.2f} {ACTIVE_BALANCE_CCY}")
            return

        ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={okx_symbol}")
        if ticker_res.get("code") != "0" or not ticker_res.get("data"):
            return
        current_price = safe_float(ticker_res["data"][0]["last"])
        if current_price <= 0:
            return

        raw_amount = safe_budget / current_price
        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
        if not formatted_sz:
            return

        order_body = json.dumps({
            "instId": okx_symbol, "tdMode": "cash", "side": "buy",
            "ordType": "market", "sz": formatted_sz
        })
        order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
        if order_res.get("code") != "0":
            DEMO_REJECTED_COOLDOWN[okx_symbol] = time.time() + DEMO_REJECTED_COOLDOWN_SEC
            log_event(f"Nakup {okx_symbol} odmietnuty ({order_res.get('msg')})")
            return

        coin_amount = float(formatted_sz)
        actual_spent = coin_amount * current_price
        entry_fee, _, total_fee = calc_simulated_fee_metrics(actual_spent, actual_spent)

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "amount": coin_amount,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "bought_at": get_sk_time_str(),
            "market_pair": okx_symbol,
            "invested_usdc": actual_spent,
            "entry_fee_usdc": entry_fee,
            "est_total_fee_usdc": total_fee,
            "gross_pnl_pct": 0.0,
            "gross_pnl_usdc": 0.0,
            "live_pnl_pct": round((-total_fee / actual_spent * 100.0) if actual_spent > 0 else 0.0, 3),
            "live_pnl_usdc": round(-total_fee, 4),
            "tf": CURRENT_TIMEFRAME,
        }
        save_persistent_data()
        log_event(f"NAKUP [TSI+RSI] [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f} ({actual_spent:.2f} {ACTIVE_BALANCE_CCY})", persist=True)
        send_telegram_msg(f"<b>NAKUP [TSI > TSL &amp; RSI &gt; 50]</b>\n<b>Par:</b> {okx_symbol}\n<b>Cena:</b> {current_price:.4f}")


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
                    del ACTIVE_TRADES[coin]
                    save_persistent_data()
                    return
                sell_amount = min(sell_amount, real_avail)

            fmt_sz = format_amount(sell_amount, lot_sz, min_sz) or f"{sell_amount:.4f}"
            order_body = json.dumps({"instId": symbol, "tdMode": "cash", "side": "sell", "ordType": "market", "sz": fmt_sz})
            sell_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            if sell_res.get("code") != "0":
                log_event(f"Predaj {symbol} chyba: {sell_res.get('msg')}", persist=True)
                return

            sell_ok = True
            gross_pnl_pct = ((curr_p - trade["entry_price"]) / trade["entry_price"]) * 100.0
            invested = safe_float(trade.get("invested_usdc"), trade["amount"] * trade["entry_price"])
            gross_pnl_usdc = invested * (gross_pnl_pct / 100.0)
            exit_val = max(0.0, invested + gross_pnl_usdc)
            _, _, total_fee = calc_simulated_fee_metrics(invested, exit_val)
            pnl_usdc = gross_pnl_usdc - total_fee
            pnl_pct = (pnl_usdc / invested * 100.0) if invested > 0 else 0.0

            record_closed_trade(symbol, pnl_pct, pnl_usdc, reason, gross_pnl_pct, gross_pnl_usdc, total_fee)
            LAST_TRADE_TIME[coin] = time.time()
            badge = "🟩" if pnl_usdc >= 0 else "🟥"
            log_event(f"{badge} PREDAJ ({reason}) {symbol} | PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)", persist=True)
            send_telegram_msg(f"{badge} <b>PREDAJ ({reason})</b>\n<b>Par:</b> {symbol}\n<b>PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)")
        except Exception as e:
            log_event(f"Chyba pri predaji {symbol}: {e}")
        finally:
            if sell_ok and coin in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin]
                save_persistent_data()


async def positions_monitor_loop():
    """
    Sleduje otvorene pozicie a predava cisto vtedy, ked nastane predajny signal (TSI < TSL and RSI < 50).
    Ziadne ine automaticke stop/TP/trailing pravidla.
    """
    global CURRENT_STAGE
    await asyncio.sleep(3)
    while True:
        try:
            if not ACTIVE_TRADES:
                CURRENT_STAGE = f"STAV: {'Aktivny' if IS_BOT_ACTIVE else 'Pozastaveny'} ({CURRENT_TIMEFRAME} · Cista logika TSI + RSI)"
                await asyncio.sleep(4)
                continue

            tf_str = CURRENT_TIMEFRAME.lower()
            for coin in list(ACTIVE_TRADES.keys()):
                if coin not in ACTIVE_TRADES:
                    continue
                trade = ACTIVE_TRADES[coin]
                symbol = trade["market_pair"]

                ticker_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
                curr_p = safe_float(ticker_res["data"][0]["last"]) if ticker_res.get("code") == "0" and ticker_res.get("data") else safe_float(trade.get("current_price"), trade["entry_price"])
                if curr_p <= 0 or coin not in ACTIVE_TRADES:
                    continue

                entry_p = safe_float(trade["entry_price"], curr_p)
                gross_pnl_pct = ((curr_p - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
                invested = safe_float(trade.get("invested_usdc"), trade["amount"] * entry_p)
                gross_pnl_usdc = invested * (gross_pnl_pct / 100.0)
                _, _, total_fee = calc_simulated_fee_metrics(invested, max(0.0, invested + gross_pnl_usdc))
                pnl_usdc = gross_pnl_usdc - total_fee
                pnl_pct = (pnl_usdc / invested * 100.0) if invested > 0 else 0.0

                trade["current_price"] = curr_p
                trade["gross_pnl_pct"] = gross_pnl_pct
                trade["gross_pnl_usdc"] = gross_pnl_usdc
                trade["est_total_fee_usdc"] = total_fee
                trade["live_pnl_pct"] = pnl_pct
                trade["live_pnl_usdc"] = pnl_usdc

                sig = await evaluate_tsi_rsi_logic(symbol, bar_tf=tf_str)
                if sig.get("sell", False):
                    await close_trade_position(coin, sig.get("sell_reason") or "TSI < TSL & RSI < 50")
                    continue

                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%)"
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(4)


async def scanner_loop():
    """
    Skenuje pary a nakupuje cisto vtedy, ked nastane nakupny signal (TSI > TSL and RSI > 50).
    """
    await asyncio.sleep(3)
    log_event(f"Skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} parov (Cista logika TSI + RSI).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 1))
            can_buy = IS_BOT_ACTIVE and (len(ACTIVE_TRADES) < max_allowed)

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue
                coin_name = symbol.split("-")[0]
                now_ts = time.time()
                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    continue

                sig = await evaluate_tsi_rsi_logic(symbol, bar_tf=tf_str)

                if not can_buy or len(ACTIVE_TRADES) >= max_allowed or coin_name in ACTIVE_TRADES:
                    await asyncio.sleep(0.2)
                    continue

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 120)):
                    continue

                if sig.get("buy", False):
                    await execute_autonomous_buy(symbol)

                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v skeneri: {e}")
        await asyncio.sleep(10)


async def top_symbols_loop():
    while True:
        try:
            await update_top_liquid_symbols()
        except Exception as e:
            log_event(f"Chyba pri aktualizacii symbolov: {e}")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_persistent_data()
    await update_top_liquid_symbols()
    log_event(f"Bot (Cista logika TSI + RSI) spusteny | Stav: {STATE_FILE}", persist=True)
    t1 = asyncio.create_task(positions_monitor_loop())
    t2 = asyncio.create_task(scanner_loop())
    t3 = asyncio.create_task(top_symbols_loop())
    try:
        yield
    finally:
        save_persistent_data()
        for t in (t1, t2, t3):
            t.cancel()
        await asyncio.gather(t1, t2, t3, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


@app.post("/api/toggle-bot")
async def toggle_bot():
    global IS_BOT_ACTIVE, CURRENT_STAGE
    IS_BOT_ACTIVE = not IS_BOT_ACTIVE
    CURRENT_STAGE = f"STAV: {'Aktivny' if IS_BOT_ACTIVE else 'Pozastaveny'} ({CURRENT_TIMEFRAME} · Cista logika TSI + RSI)"
    log_event(f"Bot: {'AKTIVNY' if IS_BOT_ACTIVE else 'POZASTAVENY'}", persist=True)
    return JSONResponse({"status": "success", "is_bot_active": IS_BOT_ACTIVE})


@app.post("/api/toggle-compounding")
async def toggle_compounding():
    SETTINGS["compounding_enabled"] = not SETTINGS.get("compounding_enabled", False)
    save_persistent_data()
    return JSONResponse({"status": "success", "compounding_enabled": SETTINGS["compounding_enabled"]})


@app.post("/api/set-budget/{amount}")
async def set_budget(amount: int):
    if amount in ALLOWED_BUDGET_CAPS:
        SETTINGS["max_budget_cap"] = float(amount)
        save_persistent_data()
        return JSONResponse({"status": "success", "max_budget_cap": amount})
    return JSONResponse({"status": "error", "message": "Neplatny rozpocet."})


@app.post("/api/set-parallel/{count}")
async def set_parallel(count: int):
    if count in [1, 2, 3, 4]:
        SETTINGS["max_parallel"] = count
        save_persistent_data()
        return JSONResponse({"status": "success", "max_parallel": count})
    return JSONResponse({"status": "error", "message": "Neplatny pocet."})


@app.post("/api/set-tf/{tf_val}")
async def set_tf(tf_val: str):
    global CURRENT_TIMEFRAME, MARKET_SCANNER_CACHE
    if tf_val.lower() in ALLOWED_TIMEFRAMES:
        CURRENT_TIMEFRAME = tf_val.upper()
        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        return JSONResponse({"status": "success", "tf": CURRENT_TIMEFRAME})
    return JSONResponse({"status": "error", "message": "Neplatny TF."})


@app.post("/api/update-strategy-settings")
async def update_strategy_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        p = await request.json()
        SETTINGS["tsi_long"] = max(2, min(200, int(p.get("tsi_long", SETTINGS["tsi_long"]))))
        SETTINGS["tsi_short"] = max(1, min(100, int(p.get("tsi_short", SETTINGS["tsi_short"]))))
        SETTINGS["tsi_signal"] = max(1, min(100, int(p.get("tsi_signal", SETTINGS["tsi_signal"]))))
        SETTINGS["rsi_len"] = max(1, min(100, int(p.get("rsi_len", SETTINGS["rsi_len"]))))
        SETTINGS["rsi_threshold"] = max(1.0, min(99.0, float(p.get("rsi_threshold", SETTINGS["rsi_threshold"]))))
        SETTINGS["require_cross_entry"] = bool(p.get("require_cross_entry", SETTINGS["require_cross_entry"]))
        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))
        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event("Nastavenia TSI + RSI ulozene.", persist=True)
        return JSONResponse({"status": "success", "settings": SETTINGS})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/manual-buy/{coin}")
async def manual_buy(coin: str):
    async with trade_lock:
        if not IS_BOT_ACTIVE:
            return JSONResponse({"status": "error", "message": "Bot je pozastaveny."})
        coin_upper = coin.upper().strip()
        max_allowed = int(SETTINGS.get("max_parallel", 1))
        if len(ACTIVE_TRADES) >= max_allowed or coin_upper in ACTIVE_TRADES:
            return JSONResponse({"status": "error", "message": "Limit pozicii alebo pozicia uz existuje."})
        okx_symbol = f"{coin_upper}-USDC"
        if okx_symbol in EXCLUDED_SYMBOLS:
            return JSONResponse({"status": "error", "message": "Par je vyluceny."})
        free_capital = await fetch_account_capital("USDC")
        budget_cap = safe_float(SETTINGS.get("max_budget_cap"), 1000.0)
        allocated = free_capital / max(1, max_allowed)
        safe_budget = min(allocated * 0.98, allocated if SETTINGS.get("compounding_enabled", False) else budget_cap)
        if safe_budget < 5.0:
            return JSONResponse({"status": "error", "message": "Nedostatok prostriedkov."})
        t_res = await okx_public_request(f"/api/v5/market/ticker?instId={okx_symbol}")
        if t_res.get("code") != "0" or not t_res.get("data"):
            return JSONResponse({"status": "error", "message": "Nepodarilo sa ziskat cenu."})
        curr_p = safe_float(t_res["data"][0]["last"])
        lot_sz, min_sz = await get_instrument_rules(okx_symbol)
        fmt_sz = format_amount(safe_budget / curr_p, lot_sz, min_sz)
        if not fmt_sz:
            return JSONResponse({"status": "error", "message": "Mnozstvo pod minimom."})
        order_res = await okx_request("POST", "/api/v5/trade/order", json.dumps({
            "instId": okx_symbol, "tdMode": "cash", "side": "buy", "ordType": "market", "sz": fmt_sz
        }))
        if order_res.get("code") != "0":
            return JSONResponse({"status": "error", "message": order_res.get("msg", "Chyba OKX")})
        amt = float(fmt_sz)
        spent = amt * curr_p
        e_fee, _, tot_fee = calc_simulated_fee_metrics(spent, spent)
        ACTIVE_TRADES[coin_upper] = {
            "entry_price": curr_p, "current_price": curr_p, "amount": amt,
            "lot_sz": lot_sz, "min_sz": min_sz, "bought_at": get_sk_time_str(),
            "market_pair": okx_symbol, "invested_usdc": spent,
            "entry_fee_usdc": e_fee, "est_total_fee_usdc": tot_fee,
            "gross_pnl_pct": 0.0, "gross_pnl_usdc": 0.0,
            "live_pnl_pct": round((-tot_fee / spent * 100.0) if spent > 0 else 0.0, 3),
            "live_pnl_usdc": round(-tot_fee, 4), "tf": CURRENT_TIMEFRAME,
        }
        save_persistent_data()
        log_event(f"Manualny nakup {okx_symbol} @ {curr_p:.4f}", persist=True)
        return JSONResponse({"status": "success", "symbol": okx_symbol})


@app.post("/api/sell-coin/{coin}")
async def sell_single_coin(coin: str):
    coin_upper = coin.upper().strip()
    if coin_upper not in ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": "Pozicia nie je otvorena."})
    symbol = ACTIVE_TRADES[coin_upper]["market_pair"]
    await close_trade_position(coin_upper, f"Rucny predaj ({symbol})")
    return JSONResponse({"status": "success", "sold": symbol})


@app.post("/api/sell-now")
async def sell_now():
    if not ACTIVE_TRADES:
        return JSONResponse({"status": "error", "message": "Ziadna aktivna pozicia."})
    sold = []
    for coin in list(ACTIVE_TRADES.keys()):
        if coin in ACTIVE_TRADES:
            symbol = ACTIVE_TRADES[coin]["market_pair"]
            await close_trade_position(coin, "Rucny okamzity predaj")
            sold.append(symbol)
    return JSONResponse({"status": "success", "sold": sold})


@app.post("/api/clear-history")
async def clear_history():
    async with trade_lock:
        CLOSED_TRADES_HISTORY.clear()
        save_persistent_data()
        return JSONResponse({"status": "success"})


@app.post("/api/clear-logs")
async def clear_logs():
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    return JSONResponse({"status": "success"})


HTML_TEMPLATE_CONTENT = r"""<!DOCTYPE html>
<html lang="sk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>BJORGUM TSI + RSI BOT</title>
    <style>
        body { background: #050811; color: #f1f5f9; font-family: system-ui, -apple-system, sans-serif; padding: 18px; }
        .wrap { max-width: 1280px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
        .card { background: #0c1324; border: 1px solid #1e293b; border-radius: 8px; padding: 14px; }
        .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; }
        .btns { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
        button { background: #131d36; color: #e2e8f0; border: 1px solid #334155; border-radius: 5px; padding: 6px 10px; cursor: pointer; font-size: 12px; }
        button.on { background: #064e3b; border-color: #10b981; color: #6ee7b7; }
        button.sell { background: #7f1d1d; border-color: #ef4444; color: #fca5a5; }
        button:disabled { opacity: 0.35; cursor: not-allowed; }
        table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 8px; }
        th, td { padding: 8px; border-bottom: 1px solid #1e293b; text-align: left; }
        .grid4 { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
        .k { font-size: 11px; color: #94a3b8; }
        .v { font-size: 18px; font-weight: 700; margin-top: 4px; }
        .pos { color: #34d399; font-weight: 700; }
        .neg { color: #f87171; font-weight: 700; }
        .logs { max-height: 180px; overflow-y: auto; font-family: monospace; font-size: 12px; color: #cbd5e1; }
        input[type="number"], input[type="text"] { background: #070b14; color: #f1f5f9; border: 1px solid #334155; border-radius: 4px; padding: 5px 8px; font-size: 12px; }
        @media (max-width: 800px) { .grid4 { grid-template-columns: repeat(2, 1fr); } }
    </style>
</head>
<body>
<div class="wrap">
    <div class="card">
        <div class="row">
            <div>
                <h2 style="margin:0;">BJORGUM TSI + RSI BOT</h2>
                <div style="font-size:12px;color:#94a3b8;margin-top:4px;">
                    Zostatok: <b id="bal">-- USDC</b> | TF: <b id="tf">{{ CURRENT_TIMEFRAME }}</b> |
                    Logika: <b>BUY (TSI &gt; TSL &amp; RSI &gt; {{ SETTINGS.rsi_threshold }})</b> / <b>SELL (TSI &lt; TSL &amp; RSI &lt; {{ SETTINGS.rsi_threshold }})</b>
                </div>
            </div>
            <div class="btns">
                <input id="buy-coin" type="text" placeholder="SOL" style="width:65px;text-transform:uppercase;">
                <button class="on" onclick="manualBuy()">BUY</button>
                <button id="bot-btn" class="on" onclick="toggleBot()">ACTIVE</button>
                <button id="sell-all-btn" class="sell" onclick="sellNow()" disabled>SELL ALL</button>
            </div>
        </div>
        <div class="row" style="margin-top:10px;padding-top:10px;border-top:1px solid #1e293b;">
            <div class="btns">
                <button onclick="setTf('5m')">5M</button>
                <button onclick="setTf('15m')">15M</button>
                <button onclick="setTf('1h')">1H</button>
                <button onclick="setTf('4h')">4H</button>
            </div>
            <div class="btns">
                <button onclick="setParallel(1)">1x</button>
                <button onclick="setParallel(2)">2x</button>
                <button onclick="setParallel(4)">4x</button>
            </div>
            <div class="btns">
                <button onclick="setBudget(500)">500</button>
                <button onclick="setBudget(1000)">1K</button>
                <button onclick="setBudget(2000)">2K</button>
            </div>
        </div>
    </div>

    <div id="stage" class="card" style="font-size:13px;color:#fbbf24;">{{ CURRENT_STAGE }}</div>

    <div class="grid4">
        <div class="card"><div class="k">Win Rate</div><div class="v" id="s-wr">0.0%</div></div>
        <div class="card"><div class="k">Total Trades</div><div class="v" id="s-tot">0</div></div>
        <div class="card"><div class="k">Win / Loss</div><div class="v" id="s-wl">0W / 0L</div></div>
        <div class="card"><div class="k">Net PnL</div><div class="v" id="s-pnl">+0.00 $</div></div>
    </div>

    <div class="card">
        <b>Parametre TSI + RSI</b>
        <div class="btns" style="margin-top:8px;">
            <label>TSI Short <input id="p-short" type="number" value="{{ SETTINGS.tsi_short }}" style="width:60px;"></label>
            <label>TSI Long <input id="p-long" type="number" value="{{ SETTINGS.tsi_long }}" style="width:60px;"></label>
            <label>TSI Signal <input id="p-sig" type="number" value="{{ SETTINGS.tsi_signal }}" style="width:60px;"></label>
            <label>RSI Len <input id="p-rsi" type="number" value="{{ SETTINGS.rsi_len }}" style="width:60px;"></label>
            <label>RSI Hranica <input id="p-thr" type="number" step="1" value="{{ SETTINGS.rsi_threshold }}" style="width:60px;"></label>
            <label><input id="p-cross" type="checkbox" {% if SETTINGS.require_cross_entry %}checked{% endif %}> Len pri pretini</label>
            <button class="on" onclick="saveParams()">ULOZIT</button>
        </div>
    </div>

    <div class="card">
        <b>Aktivne pozicie</b>
        <table>
            <thead><tr><th>Par</th><th>Vstup</th><th>Aktualna</th><th>PnL</th><th>Akcia</th></tr></thead>
            <tbody id="act-body"><tr><td colspan="5" style="color:#64748b;">Ziadne otvorene pozicie.</td></tr></tbody>
        </table>
    </div>

    <div class="card">
        <b>Skener (TSI + RSI)</b>
        <table>
            <thead><tr><th>Par</th><th>Cena</th><th>TSI</th><th>TSL</th><th>RSI</th><th>Signal</th></tr></thead>
            <tbody id="sc-body"><tr><td colspan="6" style="color:#64748b;">Nacitavam...</td></tr></tbody>
        </table>
    </div>

    <div class="card">
        <div class="row"><b>Historia obchodov</b><button onclick="clearHist()">VYCISTIT</button></div>
        <table>
            <thead><tr><th>Cas</th><th>Par</th><th>Dovoz</th><th>PnL</th></tr></thead>
            <tbody id="hist-body"><tr><td colspan="4" style="color:#64748b;">Ziadne uzavrete obchody.</td></tr></tbody>
        </table>
    </div>

    <div class="card">
        <div class="row"><b>Logy</b><button onclick="clearLogs()">VYCISTIT</button></div>
        <div class="logs" id="logs-box"></div>
    </div>
</div>
<script>
async function post(u) { return await (await fetch(u, { method: "POST" })).json(); }
async function toggleBot() { await post("/api/toggle-bot"); refresh(); }
async function setTf(t) { await post("/api/set-tf/" + t); refresh(); }
async function setParallel(n) { await post("/api/set-parallel/" + n); refresh(); }
async function setBudget(a) { await post("/api/set-budget/" + a); refresh(); }
async function sellNow() { await post("/api/sell-now"); refresh(); }
async function sellCoin(c) { await post("/api/sell-coin/" + c); refresh(); }
async function clearHist() { await post("/api/clear-history"); refresh(); }
async function clearLogs() { await post("/api/clear-logs"); refresh(); }
async function manualBuy() {
    const c = (document.getElementById("buy-coin").value || "").trim().toUpperCase();
    if (!c) return;
    await post("/api/manual-buy/" + c);
    document.getElementById("buy-coin").value = "";
    refresh();
}
async function saveParams() {
    await fetch("/api/update-strategy-settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            tsi_short: parseInt(document.getElementById("p-short").value, 10),
            tsi_long: parseInt(document.getElementById("p-long").value, 10),
            tsi_signal: parseInt(document.getElementById("p-sig").value, 10),
            rsi_len: parseInt(document.getElementById("p-rsi").value, 10),
            rsi_threshold: parseFloat(document.getElementById("p-thr").value),
            require_cross_entry: document.getElementById("p-cross").checked,
        })
    });
    refresh();
}
async function refresh() {
    const r = await fetch("/api/status", { cache: "no-store" });
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById("bal").textContent = Number(d.balance || 0).toFixed(2) + " " + (d.balance_ccy || "USDC");
    document.getElementById("tf").textContent = d.tf || "15M";
    document.getElementById("stage").textContent = d.current_stage || "";
    const bBtn = document.getElementById("bot-btn");
    bBtn.textContent = d.is_bot_active ? "ACTIVE" : "PAUSED";
    bBtn.className = d.is_bot_active ? "on" : "";

    const st = d.stats || {};
    document.getElementById("s-wr").textContent = Number(st.win_rate || 0).toFixed(1) + "%";
    document.getElementById("s-tot").textContent = st.total_trades || 0;
    document.getElementById("s-wl").textContent = (st.wins || 0) + "W / " + (st.losses || 0) + "L";
    const pnl = Number(st.total_pnl || 0);
    const pnlEl = document.getElementById("s-pnl");
    pnlEl.textContent = (pnl >= 0 ? "+" : "") + pnl.toFixed(2) + " $";
    pnlEl.className = "v " + (pnl >= 0 ? "pos" : "neg");

    const act = d.active_trades || {};
    const keys = Object.keys(act);
    document.getElementById("sell-all-btn").disabled = keys.length === 0;
    document.getElementById("act-body").innerHTML = keys.length ? keys.map(c => {
        const t = act[c];
        const u = Number(t.live_pnl_usdc || 0);
        return `<tr><td><b>${t.market_pair}</b></td><td>${Number(t.entry_price).toFixed(4)}</td><td>${Number(t.current_price).toFixed(4)}</td><td class="${u>=0?'pos':'neg'}">${(u>=0?'+':'')}${Number(t.live_pnl_pct||0).toFixed(2)}% (${(u>=0?'+':'')}${u.toFixed(2)}$)</td><td><button class="sell" onclick="sellCoin('${c}')">SELL</button></td></tr>`;
    }).join("") : '<tr><td colspan="5" style="color:#64748b;">Ziadne otvorene pozicie.</td></tr>';

    const sc = d.scanner || {};
    const scKeys = Object.keys(sc);
    document.getElementById("sc-body").innerHTML = scKeys.length ? scKeys.map(c => {
        const x = sc[c];
        const cls = x.status_color === "green" ? "pos" : (x.status_color === "red" ? "neg" : "");
        return `<tr><td><b>${x.symbol}</b></td><td>${Number(x.price||0).toFixed(4)}</td><td>${Number(x.tsi||0).toFixed(2)}</td><td>${Number(x.tsl||0).toFixed(2)}</td><td>${Number(x.rsi||0).toFixed(1)}</td><td class="${cls}">${x.signal}</td></tr>`;
    }).join("") : '<tr><td colspan="6" style="color:#64748b;">Nacitavam...</td></tr>';

    const hist = d.history || [];
    document.getElementById("hist-body").innerHTML = hist.length ? hist.map(h => {
        const u = Number(h.pnl_usdc || 0);
        return `<tr><td>${h.time}</td><td><b>${h.symbol}</b></td><td>${h.reason}</td><td class="${u>=0?'pos':'neg'}">${(u>=0?'+':'')}${u.toFixed(2)}$</td></tr>`;
    }).join("") : '<tr><td colspan="4" style="color:#64748b;">Ziadne uzavrete obchody.</td></tr>';

    document.getElementById("logs-box").innerHTML = (d.logs || []).map(l => `<div>${l}</div>`).join("");
}
refresh();
setInterval(refresh, 4000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(Template(HTML_TEMPLATE_CONTENT).render(
        IS_BOT_ACTIVE=IS_BOT_ACTIVE,
        CURRENT_TIMEFRAME=CURRENT_TIMEFRAME,
        CURRENT_STAGE=CURRENT_STAGE,
        SETTINGS=SETTINGS,
    ))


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
