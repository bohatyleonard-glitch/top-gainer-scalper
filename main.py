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


def _load_local_env_file(env_path: str = ".env"):
    """Nacita premenne z lokalneho .env suboru, ak existuje (bez prepisania systemovych ENV)."""
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


_load_local_env_file()

# --- OKX KLUCE & BEZPECNOST (VYPLN V ENV PREMENNYCH ALEBO V .env SUBORE) ---
# Priklad .env suboru v rovnakom priecinku ako tento skript:
#   OKX_API_KEY=sem_vloz_okx_api_key
#   OKX_SECRET=sem_vloz_okx_secret_key
#   OKX_PASSPHRASE=sem_vloz_okx_passphrase
#   OKX_SIMULATED=1
#   TELEGRAM_BOT_TOKEN=sem_vloz_telegram_bot_token
#   TELEGRAM_CHAT_ID=sem_vloz_telegram_chat_id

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
        return "/var/data/apex_bjorgum_sar_state.json"
    except Exception:
        return "apex_bjorgum_sar_state.json"


STATE_FILE = _resolve_state_file_path()
LOG_RETENTION_SEC = 2 * 3600
LOG_24H_RETENTION_SEC = 24 * 3600
BALANCE_CACHE_TTL_SEC = 15.0
_BALANCE_429_BACKOFF_UNTIL = 0.0

ALLOWED_TIMEFRAMES = ["3m", "5m", "8m", "10m", "15m", "20m", "30m", "45m", "1h", "2h", "4h"]
ALLOWED_BUDGET_CAPS = [500, 1000, 2000, 3000, 5000, 10000]
TARGET_TOP_PAIRS_COUNT = 20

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
CURRENT_TIMEFRAME = "20M"
CURRENT_STAGE = "STAV: Cisty start bota (20M · Bjorgum SAR Long-Only · TP 0.9% + TTP)..."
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
    "PUMP-USDC", "WIF-USDC", "ARB-USDC", "OP-USDC",
    "INJ-USDC", "SEI-USDC", "FIL-USDC", "DOT-USDC",
]
TOP_LIQUID_SYMBOLS: list[str] = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS][:TARGET_TOP_PAIRS_COUNT]

ACTIVE_TRADES: dict[str, dict] = {}
LAST_TRADE_TIME: dict[str, float] = {}
COIN_CYCLE_STATE: dict[str, str] = {}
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

# Predvoleny profil specialne vyladeny pre 20M TF (0.9% TP + TTP + BE + Fixny SL)
TF_20M_PRESET = {
    "sar_start": 0.043,
    "sar_inc": 0.043,
    "sar_max": 0.340,
    "only_confirmed": True,
    "strict_buy_sell_cycle": True,
    "use_atr_risk": False,
    "atr_len": 14,
    "atr_sl_mult": 1.3,
    "tp_pct": 0.9,
    "use_ttp": True,
    "ttp_trail_pct": 0.25,
    "use_fixed_sl": True,
    "fixed_sl_pct": 1.2,
    "use_trailing": False,
    "trail_pct": 1.5,
    "use_breakeven": True,
    "be_trigger_pct": 0.50,
    "simulate_fees": True,
    "taker_fee_pct": 0.05,
}

SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "use_btc_filter": False,
    "reentry_cooldown_sec": 30,
    **TF_20M_PRESET,
}


def apply_20m_preset_settings():
    """Aplikuje predvolene hodnoty pre 20M TF (0.9% TP aktivacia + TTP + BE + Fixny SL)."""
    for k, v in TF_20M_PRESET.items():
        SETTINGS[k] = v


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
    elif any(k in upper for k in ["BLOK", "POZASTAVENY", "ZABLOKOVANY", "PAUZA", "ZAKAZ", "CAKA"]):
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


def _sync_cycle_states_with_trades():
    for coin_k in list(ACTIVE_TRADES.keys()):
        COIN_CYCLE_STATE[coin_k.upper()] = "IN_POSITION"
    for coin_k, st_val in list(COIN_CYCLE_STATE.items()):
        if st_val == "IN_POSITION" and coin_k not in ACTIVE_TRADES:
            COIN_CYCLE_STATE[coin_k] = "AWAITING_NEW_BUY"


def save_persistent_data():
    try:
        _ensure_parent_dir(STATE_FILE)
        _prune_old_logs()
        _sync_cycle_states_with_trades()
        payload = {
            "timeframe": CURRENT_TIMEFRAME,
            "settings": SETTINGS,
            "active_trades": ACTIVE_TRADES,
            "cycle_states": COIN_CYCLE_STATE,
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
    global CURRENT_TIMEFRAME, SETTINGS, ACTIVE_TRADES, COIN_CYCLE_STATE, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
    try:
        if not os.path.exists(STATE_FILE):
            CURRENT_TIMEFRAME = "20M"
            apply_20m_preset_settings()
            return
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return
        saved_tf = str(payload.get("timeframe", "20M")).upper().strip()
        if saved_tf.lower() in ALLOWED_TIMEFRAMES:
            CURRENT_TIMEFRAME = saved_tf
        saved_settings = payload.get("settings")
        if isinstance(saved_settings, dict):
            for k, v in saved_settings.items():
                if k in SETTINGS:
                    SETTINGS[k] = v
            if "tp_pct" not in saved_settings and "atr_tp_mult" in saved_settings:
                SETTINGS["tp_pct"] = safe_float(saved_settings.get("atr_tp_mult"), 0.9)
        if CURRENT_TIMEFRAME == "20M":
            apply_20m_preset_settings()
        saved_active = payload.get("active_trades")
        if isinstance(saved_active, dict):
            ACTIVE_TRADES.clear()
            ACTIVE_TRADES.update(saved_active)
        saved_cycles = payload.get("cycle_states")
        COIN_CYCLE_STATE.clear()
        if isinstance(saved_cycles, dict):
            for k, v in saved_cycles.items():
                val_str = str(v).upper()
                if val_str in {"READY_BUY", "IN_POSITION", "AWAITING_NEW_BUY"}:
                    COIN_CYCLE_STATE[str(k).upper()] = val_str
        _sync_cycle_states_with_trades()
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


def calc_parabolic_sar_series(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    start: float = 0.043,
    inc: float = 0.043,
    max_af: float = 0.340,
) -> tuple[list[float], list[bool]]:
    n = len(closes)
    if n == 0:
        return [], []
    if n == 1:
        return [lows[0]], [closes[0] >= lows[0]]

    af_init = max(0.001, safe_float(start, 0.043))
    af_step = max(0.001, safe_float(inc, 0.043))
    af_cap = max(af_init, safe_float(max_af, 0.340))

    is_long = closes[1] >= closes[0]
    af = af_init
    sar_list: list[float] = [lows[0] if is_long else highs[0]]
    ep = highs[0] if is_long else lows[0]

    for i in range(1, n):
        prev_sar = sar_list[-1]
        h_i = highs[i]
        l_i = lows[i]

        if is_long:
            next_sar = prev_sar + af * (ep - prev_sar)
            if i >= 1:
                next_sar = min(next_sar, lows[i - 1])
            if i >= 2:
                next_sar = min(next_sar, lows[i - 2])

            if l_i < next_sar:
                is_long = False
                next_sar = max(ep, h_i)
                ep = l_i
                af = af_init
            else:
                if h_i > ep:
                    ep = h_i
                    af = min(af_cap, af + af_step)
        else:
            next_sar = prev_sar + af * (ep - prev_sar)
            if i >= 1:
                next_sar = max(next_sar, highs[i - 1])
            if i >= 2:
                next_sar = max(next_sar, highs[i - 2])

            if h_i > next_sar:
                is_long = True
                next_sar = min(ep, l_i)
                ep = h_i
                af = af_init
            else:
                if l_i < ep:
                    ep = l_i
                    af = min(af_cap, af + af_step)

        sar_list.append(next_sar)

    bull_flags = [closes[i] >= sar_list[i] for i in range(n)]
    return sar_list, bull_flags


def calc_atr_series(highs: list[float], lows: list[float], closes: list[float], length: int = 14) -> list[float]:
    n = len(closes)
    if n == 0:
        return []
    length = max(1, int(length))
    trs: list[float] = []
    for i in range(n):
        h_i = highs[i]
        l_i = lows[i]
        if i == 0:
            tr = max(0.0, h_i - l_i)
        else:
            prev_c = closes[i - 1]
            tr = max(h_i - l_i, abs(h_i - prev_c), abs(l_i - prev_c))
        trs.append(tr)

    atr_vals: list[float] = []
    for i in range(n):
        if i < length - 1:
            win = trs[: i + 1]
            atr_vals.append(sum(win) / len(win))
        elif i == length - 1:
            atr_vals.append(sum(trs[:length]) / length)
        else:
            atr_vals.append((atr_vals[-1] * (length - 1) + trs[i]) / length)
    return atr_vals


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
        return {"code": "-1", "msg": "Chybaju OKX API kluce (nastav OKX_API_KEY, OKX_SECRET, OKX_PASSPHRASE v ENV alebo .env)", "data": []}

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
    fee_rate = max(0.0, safe_float(SETTINGS.get("taker_fee_pct"), 0.05)) / 100.0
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


def scan_top_gainers_ai_sync(bar_tf: str = "20m") -> dict:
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

        sar_start = safe_float(SETTINGS.get("sar_start"), 0.043)
        sar_inc = safe_float(SETTINGS.get("sar_inc"), 0.043)
        sar_max = safe_float(SETTINGS.get("sar_max"), 0.340)
        atr_len = max(1, int(SETTINGS.get("atr_len", 14)))
        only_confirmed = bool(SETTINGS.get("only_confirmed", True))
        strict_cycle = bool(SETTINGS.get("strict_buy_sell_cycle", True))

        for chg_pct, vol_24h, last_p, inst in top_candidates:
            coin_k = inst.split("-")[0].upper()
            c_res = okx_public_request_sync(f"/api/v5/market/candles?instId={inst}&bar={bar_tf}&limit=200")
            sar_val = 0.0
            atr_val = 0.0
            sar_state_lbl = "SAR NEUTRAL"
            status_color = "muted"
            exec_sig = "CAKAJ"
            ai_score = 40.0
            risk_note = "SAR Long-Only skener"
            can_buy_candidate = False

            if c_res.get("code") == "0" and c_res.get("data") and len(c_res["data"]) >= 10:
                candles = list(reversed(c_res["data"]))
                use_candles = candles[:-1] if (only_confirmed and len(candles) >= 2) else candles
                h_s = [safe_float(c[2]) for c in use_candles]
                l_s = [safe_float(c[3]) for c in use_candles]
                c_s = [safe_float(c[4]) for c in use_candles]
                sar_series, bull_series = calc_parabolic_sar_series(h_s, l_s, c_s, sar_start, sar_inc, sar_max)
                atr_series = calc_atr_series(h_s, l_s, c_s, atr_len)
                idx = len(c_s) - 1
                sar_val = sar_series[idx]
                atr_val = atr_series[idx] if atr_series else 0.0
                is_bull = bull_series[idx]
                prev_bull = bull_series[idx - 1] if idx >= 1 else is_bull
                turn_bull = is_bull and (not prev_bull)
                turn_bear = (not is_bull) and prev_bull

                cyc_state = COIN_CYCLE_STATE.get(coin_k, "READY_BUY")
                if coin_k in ACTIVE_TRADES:
                    cyc_state = "IN_POSITION"
                elif cyc_state == "IN_POSITION":
                    cyc_state = "AWAITING_NEW_BUY"
                    COIN_CYCLE_STATE[coin_k] = "AWAITING_NEW_BUY"

                if cyc_state == "AWAITING_NEW_BUY" and turn_bull:
                    cyc_state = "READY_BUY"
                    COIN_CYCLE_STATE[coin_k] = "READY_BUY"

                sar_state_lbl = "MODRY SAR (BULL)" if is_bull else "CERVENY SAR (BEAR)"
                score = 50.0 + (15.0 if is_bull else -20.0) + (18.0 if turn_bull else 0.0) - (15.0 if turn_bear else 0.0)
                if vol_24h >= 2000000:
                    score += 8.0
                if chg_pct > 25.0:
                    score -= 12.0
                ai_score = max(0.0, min(99.0, round(score, 1)))

                if cyc_state == "IN_POSITION":
                    if turn_bear:
                        status_color = "red"
                        exec_sig = "SELL (SAR CERVENY)"
                        risk_note = "Signal na predaj otvorenej pozicie"
                    else:
                        status_color = "cyan"
                        exec_sig = "DRZ (CAKA NA SELL)"
                        risk_note = "Pozicia otvorena"
                elif strict_cycle and cyc_state == "AWAITING_NEW_BUY":
                    status_color = "yellow"
                    exec_sig = "CAKA NA NOVY SAR BUY"
                    risk_note = "Po predaji caka na dalsi obrat na modry SAR"
                elif turn_bull:
                    status_color = "green"
                    exec_sig = "BUY (SAR MODRY)"
                    risk_note = "Novy obrat SAR na modry"
                    can_buy_candidate = True
                else:
                    status_color = "muted"
                    exec_sig = "MODRY SAR (BEZ OBRATU)" if is_bull else "CERVENY SAR"
                    risk_note = "Caka na obrat na modry SAR"

            entry = {
                "symbol": inst,
                "coin": coin_k,
                "gain_24h_pct": round(chg_pct, 2),
                "vol_24h_m": round(vol_24h / 1e6, 2),
                "price": round(last_p, 5),
                "sar_val": round(sar_val, 5),
                "atr_val": round(atr_val, 5),
                "sar_state": sar_state_lbl,
                "ai_score": ai_score,
                "status_color": status_color,
                "exec_signal": exec_sig,
                "risk_note": risk_note,
                "can_buy": can_buy_candidate,
            }
            new_cache[coin_k] = entry
            if can_buy_candidate and ai_score > best_score:
                best_score = ai_score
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


async def scan_top_gainers_ai(bar_tf: str = "20m") -> dict:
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


def get_market_regime_and_sideways_sync(bar_tf: str = "20m") -> tuple[str, bool]:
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
        min_crosses, max_rng_pct = (5, 1.45) if tf_clean in ("15m", "20m") else (4, 2.20)
        is_sideways = (crosses >= min_crosses) and (rng_pct < max_rng_pct)
        if is_sideways:
            return "SIDEWAYS", True
        regime = "BULL" if ema_fast[-1] >= ema_slow[-1] else "BEAR"
        return regime, False
    except Exception:
        return "BULL", False


async def get_market_regime_and_sideways(bar_tf: str = "20m") -> tuple[str, bool]:
    return await asyncio.to_thread(get_market_regime_and_sideways_sync, bar_tf)


def check_btc_health_sync() -> bool:
    if not SETTINGS.get("use_btc_filter", False):
        return True
    try:
        res = okx_public_request_sync("/api/v5/market/candles?instId=BTC-USDC&bar=20m&limit=40")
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
        candidates_above_min = []
        candidates_any_vol = []
        for t in res["data"]:
            inst = str(t.get("instId", "")).upper().strip()
            if inst.endswith("-USDC") and inst not in EXCLUDED_SYMBOLS:
                vol_ccy = safe_float(t.get("volCcy24h"), 0.0)
                candidates_any_vol.append((vol_ccy, inst))
                if vol_ccy >= 500000.0:
                    candidates_above_min.append((vol_ccy, inst))

        candidates_above_min.sort(key=lambda x: x[0], reverse=True)
        candidates_any_vol.sort(key=lambda x: x[0], reverse=True)

        top = [inst for _, inst in candidates_above_min[:TARGET_TOP_PAIRS_COUNT] if inst not in EXCLUDED_SYMBOLS]
        if len(top) < TARGET_TOP_PAIRS_COUNT:
            for _, inst in candidates_any_vol:
                if inst not in EXCLUDED_SYMBOLS and inst not in top:
                    top.append(inst)
                if len(top) >= TARGET_TOP_PAIRS_COUNT:
                    break

        if len(top) < TARGET_TOP_PAIRS_COUNT:
            for inst in INITIAL_TOP_SYMBOLS:
                inst_u = inst.upper().strip()
                if inst_u not in EXCLUDED_SYMBOLS and inst_u not in top:
                    top.append(inst_u)
                if len(top) >= TARGET_TOP_PAIRS_COUNT:
                    break

        if top:
            TOP_LIQUID_SYMBOLS = top[:TARGET_TOP_PAIRS_COUNT]
        else:
            TOP_LIQUID_SYMBOLS = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS][:TARGET_TOP_PAIRS_COUNT]
    except Exception as e:
        log_event(f"Chyba pri aktualizacii top symbolov: {e}")


async def update_top_liquid_symbols():
    await asyncio.to_thread(update_top_liquid_symbols_sync)


def evaluate_sar_long_strategy_sync(symbol: str, bar_tf: str = "20m", exit_only_for_active: bool = False) -> dict:
    global MARKET_SCANNER_CACHE, COIN_CYCLE_STATE
    coin_key = symbol.split("-")[0].upper()
    is_demo_cooldown = time.time() < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0)

    try:
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=200")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 10:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol,
                "price": 0.0,
                "sar_val": 0.0,
                "atr_val": 0.0,
                "sar_state": "--",
                "cycle_state": COIN_CYCLE_STATE.get(coin_key, "READY_BUY"),
                "status_color": "muted",
                "exec_signal": "DEMO BLOK (SAR SKENER)" if is_demo_cooldown else "CAKAJ",
                "signal": "CHYBA DAT",
                "demo_unsupported": is_demo_cooldown,
            }
            return {"buy": False, "sell": False, "sell_reason": "", "sar_val": 0.0, "atr_val": 0.0, "block_reason": ""}

        candles = list(reversed(res["data"]))
        only_confirmed = bool(SETTINGS.get("only_confirmed", True))
        use_candles = candles[:-1] if (only_confirmed and len(candles) >= 2) else candles

        highs = [safe_float(c[2]) for c in use_candles]
        lows = [safe_float(c[3]) for c in use_candles]
        closes = [safe_float(c[4]) for c in use_candles]

        sar_start = safe_float(SETTINGS.get("sar_start"), 0.043)
        sar_inc = safe_float(SETTINGS.get("sar_inc"), 0.043)
        sar_max = safe_float(SETTINGS.get("sar_max"), 0.340)
        atr_len = max(1, int(SETTINGS.get("atr_len", 14)))

        sar_series, bull_series = calc_parabolic_sar_series(highs, lows, closes, sar_start, sar_inc, sar_max)
        atr_series = calc_atr_series(highs, lows, closes, atr_len)

        idx = len(closes) - 1
        curr_price = closes[idx]
        curr_sar = sar_series[idx]
        curr_atr = atr_series[idx] if atr_series else 0.0

        sar_is_bull = bull_series[idx]
        prev_sar_is_bull = bull_series[idx - 1] if idx >= 1 else sar_is_bull

        sar_turn_bull = sar_is_bull and (not prev_sar_is_bull)
        sar_turn_bear = (not sar_is_bull) and prev_sar_is_bull

        is_in_trade = coin_key in ACTIVE_TRADES
        strict_cycle = bool(SETTINGS.get("strict_buy_sell_cycle", True))
        cyc_state = COIN_CYCLE_STATE.get(coin_key, "READY_BUY")

        if is_in_trade:
            cyc_state = "IN_POSITION"
            COIN_CYCLE_STATE[coin_key] = "IN_POSITION"
        elif cyc_state == "IN_POSITION":
            cyc_state = "AWAITING_NEW_BUY"
            COIN_CYCLE_STATE[coin_key] = "AWAITING_NEW_BUY"

        if cyc_state == "AWAITING_NEW_BUY" and sar_turn_bull:
            cyc_state = "READY_BUY"
            COIN_CYCLE_STATE[coin_key] = "READY_BUY"

        final_buy = False
        block_reason = ""

        if not is_in_trade:
            if strict_cycle and cyc_state == "AWAITING_NEW_BUY":
                block_reason = "Caka na dalsi obrat SAR na modry po predaji (BUY->SELL->BUY)"
            elif sar_turn_bull:
                final_buy = True

        sar_state_lbl = "MODRY SAR (BULL)" if sar_is_bull else "CERVENY SAR (BEAR)"

        if is_in_trade:
            if sar_turn_bear:
                exec_sig = "SELL (SAR CERVENY)"
                status_color = "red"
                sig_code = "SELL"
            else:
                exec_sig = "DRZ (CAKA NA SELL)"
                status_color = "cyan"
                sig_code = "HOLD"
        elif final_buy:
            exec_sig = "BUY (SAR MODRY · DEMO BLOK)" if is_demo_cooldown else "BUY (SAR MODRY)"
            status_color = "green"
            sig_code = "BUY"
        elif strict_cycle and cyc_state == "AWAITING_NEW_BUY":
            exec_sig = "PO PREDAJI · CAKA NA NOVY BUY"
            status_color = "yellow"
            sig_code = "WAIT_SELL_CYCLE"
        else:
            base_lbl = "MODRY SAR (CAKA NA OBRAT)" if sar_is_bull else "CERVENY SAR (CAKA NA MODRY)"
            exec_sig = f"{base_lbl} · DEMO BLOK" if is_demo_cooldown else base_lbl
            status_color = "muted"
            sig_code = "WAIT"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(curr_price, 5),
            "sar_val": round(curr_sar, 5),
            "atr_val": round(curr_atr, 5),
            "sar_state": sar_state_lbl,
            "cycle_state": cyc_state,
            "status_color": status_color,
            "exec_signal": exec_sig,
            "signal": sig_code,
            "demo_unsupported": is_demo_cooldown,
        }

        return {
            "buy": False if exit_only_for_active else final_buy,
            "sell": sar_turn_bear,
            "sell_reason": f"SAR obrat na cerveny (SELL) ({symbol})" if sar_turn_bear else "",
            "sar_val": curr_sar,
            "atr_val": curr_atr,
            "block_reason": block_reason,
        }
    except Exception as e:
        log_event(f"Vynimka pri SAR vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "sar_val": 0.0, "atr_val": 0.0, "block_reason": ""}


async def evaluate_sar_long_strategy(symbol: str, bar_tf: str = "20m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_sar_long_strategy_sync, symbol, bar_tf, exit_only_for_active)


async def execute_autonomous_buy(okx_symbol: str, atr_val: float = 0.0, source_tag: str = "SAR_AUTO"):
    global ACTIVE_TRADES, LAST_TRADE_TIME, COIN_CYCLE_STATE
    async with trade_lock:
        if okx_symbol in EXCLUDED_SYMBOLS:
            return
        coin_name = okx_symbol.split("-")[0].upper()
        now_ts = time.time()
        max_allowed = int(SETTINGS.get("max_parallel", 1))

        if coin_name in ACTIVE_TRADES or COIN_CYCLE_STATE.get(coin_name) == "IN_POSITION":
            return
        if len(ACTIVE_TRADES) >= max_allowed:
            return
        if bool(SETTINGS.get("strict_buy_sell_cycle", True)) and COIN_CYCLE_STATE.get(coin_name) == "AWAITING_NEW_BUY":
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
            log_event(f"Par {okx_symbol} odmietnuty v Demo rezime ({err_msg}) - pauza {int(DEMO_REJECTED_COOLDOWN_SEC // 60)} min. (v skeneri ostava zobrazeny).")
            return

        coin_amount = float(formatted_sz)
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", True))
        fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.2)
        fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None

        use_atr_risk = bool(SETTINGS.get("use_atr_risk", False))
        use_ttp = bool(SETTINGS.get("use_ttp", True))
        ttp_trail_pct = safe_float(SETTINGS.get("ttp_trail_pct"), 0.25)
        atr_sl_mult = safe_float(SETTINGS.get("atr_sl_mult"), 1.3)
        tp_pct_val = safe_float(SETTINGS.get("tp_pct"), 0.9)
        atr_sl_price = (current_price - atr_val * atr_sl_mult) if (use_atr_risk and atr_val > 0) else None
        tp_price = (current_price * (1.0 + (tp_pct_val / 100.0))) if (tp_pct_val > 0) else None

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "use_fixed_sl": use_fixed_sl,
            "fixed_sl_price": fixed_sl_price,
            "fixed_sl_pct": fixed_sl_pct,
            "atr_sl_price": atr_sl_price,
            "tp_pct": tp_pct_val,
            "tp_price": tp_price,
            "ttp_enabled": use_ttp,
            "ttp_trail_pct": ttp_trail_pct,
            "ttp_active": False,
            "ttp_stop_price": None,
            "be_active": False,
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
            "source": source_tag,
        }
        COIN_CYCLE_STATE[coin_name] = "IN_POSITION"
        save_persistent_data()

        sl_part = f" | ATR SL: {atr_sl_price:.4f}" if atr_sl_price else ""
        if use_ttp and tp_pct_val > 0 and tp_price:
            tp_part = f" | TTP aktivacia @{tp_pct_val}% ({tp_price:.4f}) / odstup {ttp_trail_pct}%"
        elif use_atr_risk and tp_price:
            tp_part = f" | TP (+{tp_pct_val}%): {tp_price:.4f}"
        else:
            tp_part = ""
        fixed_sl_info = f" | Fixny SL: -{fixed_sl_pct}% ({fixed_sl_price:.4f})" if (use_fixed_sl and fixed_sl_price) else ""
        log_event(
            f"NAKUP [SAR Modry Long · {source_tag}] [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f} {ACTIVE_BALANCE_CCY} | "
            f"Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}{sl_part}{tp_part}{fixed_sl_info}",
            persist=True,
        )
        send_telegram_msg(
            f"<b>NAKUP [SAR Modry Long · TF: {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>Par:</b> {okx_symbol}\n"
            f"<b>Vstup:</b> {current_price:.4f}\n"
            f"<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}"
            + (f"\n<b>ATR SL:</b> {atr_sl_price:.4f}" if atr_sl_price else "")
            + (f"\n<b>TTP aktivacia (+{tp_pct_val}%):</b> {tp_price:.4f} (odstup {ttp_trail_pct}%)" if (use_ttp and tp_price) else (f"\n<b>TP (+{tp_pct_val}%):</b> {tp_price:.4f}" if (use_atr_risk and tp_price) else ""))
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
    global ACTIVE_TRADES, LAST_TRADE_TIME, COIN_CYCLE_STATE
    coin_upper = coin.upper().strip()
    async with trade_lock:
        if coin_upper not in ACTIVE_TRADES:
            return
        trade = ACTIVE_TRADES[coin_upper]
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

            real_avail = await fetch_coin_available_balance(coin_upper)
            if real_avail is not None:
                if real_avail < min_sz:
                    log_event(f"Pozicia {symbol} uz nema predajny zostatok na OKX ({real_avail} < {min_sz}) - uvolnujem zo zoznamu.", persist=False)
                    del ACTIVE_TRADES[coin_upper]
                    COIN_CYCLE_STATE[coin_upper] = "AWAITING_NEW_BUY"
                    LAST_TRADE_TIME[coin_upper] = time.time()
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
                    log_event(f"Predaj {symbol} zlyhal {fail_cnt}x ({sell_res.get('msg')}) - uvolnujem poziciu.", persist=False)
                    del ACTIVE_TRADES[coin_upper]
                    COIN_CYCLE_STATE[coin_upper] = "AWAITING_NEW_BUY"
                    LAST_TRADE_TIME[coin_upper] = time.time()
                    save_persistent_data()
                else:
                    log_event(f"Predaj {symbol} vratil chybu ({sell_res.get('msg')}) - pokus #{fail_cnt}/10.", persist=False)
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
            LAST_TRADE_TIME[coin_upper] = time.time()
            COIN_CYCLE_STATE[coin_upper] = "AWAITING_NEW_BUY"
            log_event(f"{result_square} Uzavreta pozicia ({reason}) pre {symbol} | Cisty PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $) -> caka na novy SAR BUY", persist=False)
            send_telegram_msg(
                f"{result_square} <b>UZAVRETA POZICIA ({reason})</b>\n"
                f"<b>Par:</b> {symbol}\n"
                f"<b>Cisty PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)"
            )
        except Exception as e:
            log_event(f"Chyba pri zatvarani {symbol}: {e}")
        finally:
            if sell_ok and coin_upper in ACTIVE_TRADES:
                del ACTIVE_TRADES[coin_upper]
                COIN_CYCLE_STATE[coin_upper] = "AWAITING_NEW_BUY"
                save_persistent_data()


async def positions_exit_monitor_loop():
    global ACTIVE_TRADES, CURRENT_STAGE
    await asyncio.sleep(3)
    while True:
        if not ACTIVE_TRADES:
            if IS_BOT_ACTIVE:
                CURRENT_STAGE = f"STAV: Bot aktivny ({CURRENT_TIMEFRAME} · SAR Long-Only · TP {SETTINGS.get('tp_pct', 0.9)}% + TTP · Max {SETTINGS.get('max_parallel', 4)}x). Cakam na signal..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
            await asyncio.sleep(4)
            continue

        try:
            tf_str = CURRENT_TIMEFRAME.lower()
            use_be = bool(SETTINGS.get("use_breakeven", True))
            be_trig = safe_float(SETTINGS.get("be_trigger_pct"), 0.50)
            use_ts = bool(SETTINGS.get("use_trailing", False))
            ts_pct = safe_float(SETTINGS.get("trail_pct"), 1.5)
            use_atr_risk = bool(SETTINGS.get("use_atr_risk", False))
            tp_pct_now = safe_float(SETTINGS.get("tp_pct"), 0.9)
            use_ttp_now = bool(SETTINGS.get("use_ttp", True))
            ttp_trail_pct_now = max(0.01, safe_float(SETTINGS.get("ttp_trail_pct"), 0.25))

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

                atr_sl_p = safe_float(trade.get("atr_sl_price"), 0.0)
                tp_p = entry_p * (1.0 + (tp_pct_now / 100.0)) if (tp_pct_now > 0 and entry_p > 0) else 0.0
                trade["tp_pct"] = tp_pct_now
                trade["tp_price"] = tp_p if tp_p > 0 else None
                trade["ttp_enabled"] = use_ttp_now
                trade["ttp_trail_pct"] = ttp_trail_pct_now

                # Automaticka aktivacia Trailing Take Profit (TTP) po dosiahnuti TP (%)
                if use_ttp_now and tp_p > 0:
                    if not trade.get("ttp_active", False) and highest_p >= tp_p:
                        trade["ttp_active"] = True
                        log_event(
                            f"TTP aktivovany pre {symbol} po dosiahnuti TP +{tp_pct_now:.2f}% ({tp_p:.4f}) | Max: {highest_p:.4f} | Odstup: {ttp_trail_pct_now:.2f}%",
                            persist=True,
                        )
                    if trade.get("ttp_active", False):
                        raw_ttp_stop = highest_p * (1.0 - (ttp_trail_pct_now / 100.0))
                        ttp_stop_p = max(raw_ttp_stop, tp_p)
                        trade["ttp_stop_price"] = ttp_stop_p
                        if current_price <= ttp_stop_p:
                            peak_gain_pct = ((highest_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
                            await close_trade_position(
                                coin,
                                f"TTP uzamknuty zisk (odstup {ttp_trail_pct_now:.2f}% z maxima +{peak_gain_pct:.2f}%)",
                            )
                            continue
                    else:
                        trade["ttp_stop_price"] = None
                else:
                    trade["ttp_active"] = False
                    trade["ttp_stop_price"] = None

                if use_atr_risk and atr_sl_p > 0 and current_price <= atr_sl_p:
                    await close_trade_position(coin, f"ATR Stop-Loss ({atr_sl_p:.4f})")
                    continue

                if (not use_ttp_now) and use_atr_risk and tp_p > 0 and current_price >= tp_p:
                    await close_trade_position(coin, f"TP +{tp_pct_now:.2f}% ({tp_p:.4f})")
                    continue

                use_fixed_sl_now = bool(SETTINGS.get("use_fixed_sl", True))
                fixed_sl_pct_now = safe_float(SETTINGS.get("fixed_sl_pct"), 1.2)
                fixed_sl_price_now = entry_p * (1.0 - (fixed_sl_pct_now / 100.0))
                trade["use_fixed_sl"] = use_fixed_sl_now
                trade["fixed_sl_pct"] = fixed_sl_pct_now
                trade["fixed_sl_price"] = fixed_sl_price_now

                if use_be and not trade.get("be_active", False):
                    if current_price >= entry_p * (1.0 + (be_trig / 100.0)):
                        trade["be_active"] = True
                        log_event(f"Break-Even aktivovany pre {symbol} pri +{pnl_pct:.2f}%.")

                if use_be and trade.get("be_active", False) and current_price <= entry_p:
                    await close_trade_position(coin, "Break-Even Exit (ochrana vstupu)")
                    continue

                if use_fixed_sl_now and current_price <= fixed_sl_price_now:
                    await close_trade_position(coin, f"Fixny Stop-Loss (-{fixed_sl_pct_now}%)")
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

                sig = await evaluate_sar_long_strategy(symbol, bar_tf=tf_str, exit_only_for_active=True)
                if sig.get("sell", False):
                    sell_rsn = sig.get("sell_reason") or "SAR obrat na cerveny (SELL)"
                    log_event(f"SIGNAL PREDAJA [{symbol}]: {sell_rsn} -> odosielam okamzity predaj.")
                    await close_trade_position(coin, sell_rsn)
                    continue

                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%)"
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(4)


async def autonomous_scanner_loop():
    global IS_SIDEWAYS_MARKET, MARKET_REGIME
    await asyncio.sleep(3)
    log_event(f"Autonomny SAR skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov (TF: {CURRENT_TIMEFRAME} · TP {SETTINGS.get('tp_pct', 0.9)}% + TTP).")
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
                coin_name = symbol.split("-")[0].upper()
                now_ts = time.time()

                # Vzdy vyhodnotime SAR stav pre zobrazenie v skeneri (aj ked Demo nakup odmietlo)
                sig = await evaluate_sar_long_strategy(symbol, bar_tf=tf_str, exit_only_for_active=False)
                update_shadow_trades_from_scanner()

                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    await asyncio.sleep(0.15)
                    continue

                if not can_buy_now or len(ACTIVE_TRADES) >= max_allowed or coin_name in ACTIVE_TRADES:
                    await asyncio.sleep(0.2)
                    continue

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 30)):
                    continue

                if sig.get("buy", False):
                    await execute_autonomous_buy(symbol, atr_val=safe_float(sig.get("atr_val"), 0.0), source_tag="SAR_AUTO")
                elif sig.get("block_reason"):
                    log_block_throttled(symbol, sig["block_reason"], cooldown_sec=180.0)

                await asyncio.sleep(0.25)

            pick = await scan_top_gainers_ai(tf_str)
            if can_buy_now and len(ACTIVE_TRADES) < max_allowed and pick and pick.get("can_buy"):
                g_sym = str(pick.get("symbol", "")).upper()
                g_coin = str(pick.get("coin", "")).upper()
                now_ts = time.time()
                if (
                    g_sym
                    and g_coin
                    and g_sym not in EXCLUDED_SYMBOLS
                    and g_coin not in ACTIVE_TRADES
                    and now_ts >= DEMO_REJECTED_COOLDOWN.get(g_sym, 0.0)
                    and not (g_coin in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[g_coin] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 30)))
                ):
                    await execute_autonomous_buy(g_sym, atr_val=safe_float(pick.get("atr_val"), 0.0), source_tag="TOP_GAINER_SAR")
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
        f"Autonomny APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · TF {CURRENT_TIMEFRAME} · TP {SETTINGS.get('tp_pct', 0.9)}% + TTP) spusteny | Stav: {STATE_FILE}",
        persist=True,
    )
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · TF {CURRENT_TIMEFRAME} · TP {SETTINGS.get('tp_pct', 0.9)}% + TTP) pripraveny!")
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
    global CURRENT_TIMEFRAME, MARKET_SCANNER_CACHE, MARKET_REGIME, IS_SIDEWAYS_MARKET
    tf_lower = tf_val.lower()
    if tf_lower in ALLOWED_TIMEFRAMES:
        CURRENT_TIMEFRAME = tf_val.upper()
        MARKET_SCANNER_CACHE.clear()
        preset_applied = False
        if CURRENT_TIMEFRAME == "20M":
            apply_20m_preset_settings()
            preset_applied = True
        regime_now, sideways_now = await get_market_regime_and_sideways(tf_lower)
        MARKET_REGIME = regime_now
        IS_SIDEWAYS_MARKET = sideways_now
        save_persistent_data()
        if preset_applied:
            log_event("Casovy ramec (TF) zmeneny na 20M -> aktivovany predvoleny 20M profil (TP 0.9% + TTP 0.25% + BE 0.50% + SL 1.2%).", persist=True)
        else:
            log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME}", persist=True)
        return JSONResponse({
            "status": "success",
            "tf": CURRENT_TIMEFRAME,
            "market_regime": regime_now,
            "preset_applied": preset_applied,
            "settings": get_strategy_settings_dict(),
        })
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
    max_allowed = int(SETTINGS.get("max_parallel", 1))
    can_buy_now = IS_BOT_ACTIVE and (len(ACTIVE_TRADES) < max_allowed) and (await check_btc_health())
    if can_buy_now and pick and pick.get("can_buy"):
        g_sym = str(pick.get("symbol", "")).upper()
        g_coin = str(pick.get("coin", "")).upper()
        now_ts = time.time()
        if (
            g_sym
            and g_coin
            and g_sym not in EXCLUDED_SYMBOLS
            and g_coin not in ACTIVE_TRADES
            and now_ts >= DEMO_REJECTED_COOLDOWN.get(g_sym, 0.0)
            and not (g_coin in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[g_coin] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 30)))
        ):
            await execute_autonomous_buy(g_sym, atr_val=safe_float(pick.get("atr_val"), 0.0), source_tag="TOP_GAINER_SAR")
    return JSONResponse({"status": "success", "pick": pick, "top_gainers": TOP_GAINER_SCANNER_CACHE})


@app.post("/api/clear-stuck-trades")
async def api_clear_stuck_trades():
    async with trade_lock:
        cnt = len(ACTIVE_TRADES)
        for c_key in list(ACTIVE_TRADES.keys()):
            COIN_CYCLE_STATE[c_key.upper()] = "AWAITING_NEW_BUY"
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


@app.post("/api/remove-history-section")
async def api_remove_history_section():
    return JSONResponse({"status": "success", "removed": True})


@app.post("/api/update-strategy-settings")
async def update_strategy_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        p = await request.json()
        SETTINGS["sar_start"] = max(0.001, min(0.5, float(p.get("sar_start", SETTINGS["sar_start"]))))
        SETTINGS["sar_inc"] = max(0.001, min(0.5, float(p.get("sar_inc", SETTINGS["sar_inc"]))))
        SETTINGS["sar_max"] = max(SETTINGS["sar_start"], min(1.0, float(p.get("sar_max", SETTINGS["sar_max"]))))
        SETTINGS["only_confirmed"] = bool(p.get("only_confirmed", SETTINGS["only_confirmed"]))
        SETTINGS["strict_buy_sell_cycle"] = bool(p.get("strict_buy_sell_cycle", SETTINGS["strict_buy_sell_cycle"]))

        SETTINGS["use_atr_risk"] = bool(p.get("use_atr_risk", SETTINGS["use_atr_risk"]))
        SETTINGS["atr_len"] = max(1, min(100, int(p.get("atr_len", SETTINGS["atr_len"]))))
        SETTINGS["atr_sl_mult"] = max(0.1, min(20.0, float(p.get("atr_sl_mult", SETTINGS["atr_sl_mult"]))))
        raw_tp = p.get("tp_pct", p.get("atr_tp_mult", SETTINGS.get("tp_pct", 0.9)))
        SETTINGS["tp_pct"] = max(0.05, min(500.0, float(raw_tp)))

        SETTINGS["use_ttp"] = bool(p.get("use_ttp", SETTINGS.get("use_ttp", True)))
        SETTINGS["ttp_trail_pct"] = max(0.01, min(50.0, float(p.get("ttp_trail_pct", SETTINGS.get("ttp_trail_pct", 0.25)))))

        SETTINGS["use_fixed_sl"] = bool(p.get("use_fixed_sl", SETTINGS["use_fixed_sl"]))
        SETTINGS["fixed_sl_pct"] = max(0.1, min(50.0, float(p.get("fixed_sl_pct", SETTINGS["fixed_sl_pct"]))))
        SETTINGS["use_trailing"] = bool(p.get("use_trailing", SETTINGS["use_trailing"]))
        SETTINGS["trail_pct"] = max(0.1, min(50.0, float(p.get("trail_pct", SETTINGS["trail_pct"]))))
        SETTINGS["use_breakeven"] = bool(p.get("use_breakeven", SETTINGS["use_breakeven"]))
        SETTINGS["be_trigger_pct"] = max(0.05, min(50.0, float(p.get("be_trigger_pct", SETTINGS["be_trigger_pct"]))))

        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))

        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event("Nastavenia Bjorgum SAR Long-Only aktualizovane.", persist=True)
        return JSONResponse({"status": "success", "settings": get_strategy_settings_dict()})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


@app.post("/api/manual-buy/{coin}")
async def manual_buy(coin: str):
    global ACTIVE_TRADES, LAST_TRADE_TIME, COIN_CYCLE_STATE
    async with trade_lock:
        try:
            if not IS_BOT_ACTIVE:
                return JSONResponse({"status": "error", "message": "Bot je pozastaveny."})
            coin_upper = coin.upper().strip()
            max_allowed = int(SETTINGS.get("max_parallel", 1))
            if len(ACTIVE_TRADES) >= max_allowed or coin_upper in ACTIVE_TRADES or COIN_CYCLE_STATE.get(coin_upper) == "IN_POSITION":
                return JSONResponse({"status": "error", "message": "Dosiahnuty limit paralelnych pozicii alebo par uz je nakupeny."})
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
            use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", True))
            fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.2)
            fixed_sl_price = (current_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None
            tp_pct_val = safe_float(SETTINGS.get("tp_pct"), 0.9)
            use_ttp = bool(SETTINGS.get("use_ttp", True))
            ttp_trail_pct = safe_float(SETTINGS.get("ttp_trail_pct"), 0.25)
            tp_price = (current_price * (1.0 + (tp_pct_val / 100.0))) if (tp_pct_val > 0) else None

            ACTIVE_TRADES[coin_upper] = {
                "entry_price": current_price,
                "current_price": current_price,
                "highest_price": current_price,
                "use_fixed_sl": use_fixed_sl,
                "fixed_sl_price": fixed_sl_price,
                "fixed_sl_pct": fixed_sl_pct,
                "atr_sl_price": None,
                "tp_pct": tp_pct_val,
                "tp_price": tp_price,
                "ttp_enabled": use_ttp,
                "ttp_trail_pct": ttp_trail_pct,
                "ttp_active": False,
                "ttp_stop_price": None,
                "be_active": False,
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
            COIN_CYCLE_STATE[coin_upper] = "IN_POSITION"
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
    <title>APEX BJORGUM SAR BOT (LONG ONLY · BUY -> SELL -> BUY)</title>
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
        .settings-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
        .settings-group { background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 7px; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px; }
        .settings-group-title { font-family: var(--font-mono); font-size: 0.66rem; font-weight: 700; color: var(--accent-cyan); text-transform: uppercase; border-bottom: 1px solid var(--border-subtle); padding-bottom: 6px; }
        .setting-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.72rem; color: var(--text-secondary); }
        .setting-input { background: #070d1b; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); border-radius: 5px; padding: 4px 7px; font-size: 0.68rem; width: 82px; text-align: right; }
        .setting-checkbox { width: 15px; height: 15px; accent-color: var(--accent-cyan); cursor: pointer; }
        .settings-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; border-top: 1px solid var(--border-subtle); padding-top: 11px; }
        .section-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
        .section-title { font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-secondary); font-family: var(--font-mono); }
        .table-scroll { max-height: 360px; overflow-y: auto; }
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
                    <h1>APEX BJORGUM SAR BOT (LONG ONLY · BUY &rarr; SELL &rarr; BUY)</h1>
                    <div class="telemetry-strip">
                        <span>Zostatok: <b id="header-balance" class="telemetry-val">-- USDC</b></span>
                        <span>TF: <b id="header-tf" class="telemetry-val">{{ CURRENT_TIMEFRAME }}</b></span>
                        <span>Paralelne: <b id="header-parallel" class="telemetry-val-cyan">{{ SETTINGS.max_parallel }}x</b></span>
                        <span>SAR: <b id="header-sar" class="telemetry-val-cyan">{{ SETTINGS.sar_start }} / {{ SETTINGS.sar_inc }} / {{ SETTINGS.sar_max }}</b></span>
                        <span>Rezime: <b class="telemetry-val">LONG ONLY (BUY&rarr;SELL&rarr;BUY)</b></span>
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
                    <button class="tf-btn btn btn-mini" data-tf="3M" onclick="setTf('3m')">3M</button>
                    <button class="tf-btn btn btn-mini" data-tf="5M" onclick="setTf('5m')">5M</button>
                    <button class="tf-btn btn btn-mini" data-tf="8M" onclick="setTf('8m')">8M</button>
                    <button class="tf-btn btn btn-mini" data-tf="15M" onclick="setTf('15m')">15M</button>
                    <button class="tf-btn btn btn-mini" data-tf="20M" onclick="setTf('20m')">20M</button>
                    <button class="tf-btn btn btn-mini" data-tf="30M" onclick="setTf('30m')">30M</button>
                    <button class="tf-btn btn btn-mini" data-tf="1H" onclick="setTf('1h')">1H</button>
                    <button class="tf-btn btn btn-mini" data-tf="4H" onclick="setTf('4h')">4H</button>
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
            <div class="section-header"><span class="section-title">Nastavenia Bjorgum SAR (Modry = Buy, Cerveny = Sell · Cyklus BUY &rarr; SELL &rarr; BUY)</span></div>
            <div class="quantum-panel settings-panel">
                <div class="settings-grid">
                    <div class="settings-group">
                        <div class="settings-group-title">1. Parabolic SAR (Buy / Sell)</div>
                        <div class="setting-row"><label for="s-sar-start">SAR Start</label><input type="number" id="s-sar-start" class="setting-input" step="0.001" value="{{ SETTINGS.sar_start }}"></div>
                        <div class="setting-row"><label for="s-sar-inc">SAR Increment</label><input type="number" id="s-sar-inc" class="setting-input" step="0.001" value="{{ SETTINGS.sar_inc }}"></div>
                        <div class="setting-row"><label for="s-sar-max">SAR Max</label><input type="number" id="s-sar-max" class="setting-input" step="0.01" value="{{ SETTINGS.sar_max }}"></div>
                        <div class="setting-row"><label for="s-only-confirmed">Len po zavreti sviecky</label><input type="checkbox" id="s-only-confirmed" class="setting-checkbox" {% if SETTINGS.only_confirmed %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-strict-cycle">Prisny cyklus BUY&rarr;SELL&rarr;BUY</label><input type="checkbox" id="s-strict-cycle" class="setting-checkbox" {% if SETTINGS.strict_buy_sell_cycle %}checked{% endif %}></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">2. Volitelny ATR SL / TP</div>
                        <div class="setting-row"><label for="s-use-atr">Pouzit fixny ATR SL / TP</label><input type="checkbox" id="s-use-atr" class="setting-checkbox" {% if SETTINGS.use_atr_risk %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-atr-len">ATR dlzka</label><input type="number" id="s-atr-len" class="setting-input" value="{{ SETTINGS.atr_len }}"></div>
                        <div class="setting-row"><label for="s-atr-sl">SL nasobok ATR</label><input type="number" id="s-atr-sl" class="setting-input" step="0.1" value="{{ SETTINGS.atr_sl_mult }}"></div>
                        <div class="setting-row"><label for="s-tp-pct">TP (% / TTP aktivacia)</label><input type="number" id="s-tp-pct" class="setting-input" step="0.1" value="{{ SETTINGS.tp_pct }}"></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">3. Ochrany, TTP &amp; Poplatky</div>
                        <div class="setting-row"><label for="s-use-ttp">TTP zapnuty (po TP %)</label><input type="checkbox" id="s-use-ttp" class="setting-checkbox" {% if SETTINGS.use_ttp %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ttp-trail">TTP odstup od maxima (%)</label><input type="number" id="s-ttp-trail" class="setting-input" step="0.05" value="{{ SETTINGS.ttp_trail_pct }}"></div>
                        <div class="setting-row"><label for="s-use-sl">Fixny SL zapnuty</label><input type="checkbox" id="s-use-sl" class="setting-checkbox" {% if SETTINGS.use_fixed_sl %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-sl-pct">Fixny SL (%)</label><input type="number" id="s-sl-pct" class="setting-input" step="0.1" value="{{ SETTINGS.fixed_sl_pct }}"></div>
                        <div class="setting-row"><label for="s-use-ts">Trailing Stop zapnuty</label><input type="checkbox" id="s-use-ts" class="setting-checkbox" {% if SETTINGS.use_trailing %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-ts-pct">Trailing Stop (%)</label><input type="number" id="s-ts-pct" class="setting-input" step="0.1" value="{{ SETTINGS.trail_pct }}"></div>
                        <div class="setting-row"><label for="s-use-be">Break-Even zapnuty</label><input type="checkbox" id="s-use-be" class="setting-checkbox" {% if SETTINGS.use_breakeven %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-be-trig">BE aktivacia (%)</label><input type="number" id="s-be-trig" class="setting-input" step="0.05" value="{{ SETTINGS.be_trigger_pct }}"></div>
                        <div class="setting-row"><label for="s-sim-fees">Simulovat poplatky</label><input type="checkbox" id="s-sim-fees" class="setting-checkbox" {% if SETTINGS.simulate_fees %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-fee-pct">Poplatok 1 strana (%)</label><input type="number" id="s-fee-pct" class="setting-input" step="0.01" value="{{ SETTINGS.taker_fee_pct }}"></div>
                    </div>
                </div>
                <div class="settings-footer">
                    <span id="settings-status" class="text-green mono">Predvoleny 20M profil (TP 0.9% + TTP 0.25% + BE 0.50% + SL 1.2%).</span>
                    <button class="btn btn-on" onclick="saveStrategySettings()">ULOZIT NASTAVENIA</button>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Aktivne pozicie</span></div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Par</th><th>Vstup</th><th>Aktualna</th><th>Cisty PnL</th><th>Stav ochrany</th><th>Akcia</th></tr></thead>
                    <tbody id="active-trades-body"><tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Skener parov · TOP 20 likvidnych (okrem BTC/ETH · Bjorgum SAR Modry=Buy / Cerveny=Sell · Cyklus BUY&rarr;SELL&rarr;BUY)</span>
                <span id="scanner-top20-count" class="badge badge-cyan">TOP 20</span>
            </div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>#</th><th>Par</th><th>Cena</th><th>SAR</th><th>ATR</th><th>SAR Stav</th><th>Cyklus</th><th>Signal</th></tr></thead>
                    <tbody id="scanner-body"><tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:16px;">Nacitavam data...</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">AI Top Gainer Scanner (OKX Spot · Bjorgum SAR Long-Only)</span>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                    <span id="ai-gainer-pick" class="badge badge-cyan">AI Najbezpecnejsi: --</span>
                    <button class="btn btn-mini btn-on" onclick="scanTopGainersNow()">SKENOVAT TOP GAINERS</button>
                </div>
            </div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Par</th><th>24h Rast</th><th>Cena</th><th>SAR</th><th>AI Score</th><th>SAR Stav</th><th>Signal</th></tr></thead>
                    <tbody id="top-gainers-body"><tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Cakam na AI Top Gainer sken...</td></tr></tbody>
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

        function escapeHtml(val) {
            return String(val ?? "")
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;")
                .replace(/'/g, "&#39;");
        }

        function applySettingsToForm(s) {
            if (!s || typeof s !== "object") return;
            if (s.sar_start !== undefined) document.getElementById("s-sar-start").value = s.sar_start;
            if (s.sar_inc !== undefined) document.getElementById("s-sar-inc").value = s.sar_inc;
            if (s.sar_max !== undefined) document.getElementById("s-sar-max").value = s.sar_max;
            if (s.only_confirmed !== undefined) document.getElementById("s-only-confirmed").checked = Boolean(s.only_confirmed);
            if (s.strict_buy_sell_cycle !== undefined) document.getElementById("s-strict-cycle").checked = Boolean(s.strict_buy_sell_cycle);
            if (s.use_atr_risk !== undefined) document.getElementById("s-use-atr").checked = Boolean(s.use_atr_risk);
            if (s.atr_len !== undefined) document.getElementById("s-atr-len").value = s.atr_len;
            if (s.atr_sl_mult !== undefined) document.getElementById("s-atr-sl").value = s.atr_sl_mult;
            if (s.tp_pct !== undefined) document.getElementById("s-tp-pct").value = s.tp_pct;
            if (s.use_ttp !== undefined) document.getElementById("s-use-ttp").checked = Boolean(s.use_ttp);
            if (s.ttp_trail_pct !== undefined) document.getElementById("s-ttp-trail").value = s.ttp_trail_pct;
            if (s.use_fixed_sl !== undefined) document.getElementById("s-use-sl").checked = Boolean(s.use_fixed_sl);
            if (s.fixed_sl_pct !== undefined) document.getElementById("s-sl-pct").value = s.fixed_sl_pct;
            if (s.use_trailing !== undefined) document.getElementById("s-use-ts").checked = Boolean(s.use_trailing);
            if (s.trail_pct !== undefined) document.getElementById("s-ts-pct").value = s.trail_pct;
            if (s.use_breakeven !== undefined) document.getElementById("s-use-be").checked = Boolean(s.use_breakeven);
            if (s.be_trigger_pct !== undefined) document.getElementById("s-be-trig").value = s.be_trigger_pct;
            if (s.simulate_fees !== undefined) document.getElementById("s-sim-fees").checked = Boolean(s.simulate_fees);
            if (s.taker_fee_pct !== undefined) document.getElementById("s-fee-pct").value = s.taker_fee_pct;
            if (s.sar_start !== undefined && s.sar_inc !== undefined && s.sar_max !== undefined) {
                document.getElementById("header-sar").textContent = s.sar_start + " / " + s.sar_inc + " / " + s.sar_max;
            }
        }

        function syncControlHighlights() {
            document.querySelectorAll(".tf-btn").forEach((btn) => {
                const bTf = (btn.getAttribute("data-tf") || "").toUpperCase();
                if (bTf === String(activeTfUi || "").toUpperCase()) btn.classList.add("btn-active-pill");
                else btn.classList.remove("btn-active-pill");
            });
            document.querySelectorAll(".parallel-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                if (bVal === parseInt(activeParallelUi || 0, 10)) btn.classList.add("btn-active-pill");
                else btn.classList.remove("btn-active-pill");
            });
            document.querySelectorAll(".budget-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                if (bVal === parseInt(activeBudgetUi || 0, 10)) btn.classList.add("btn-active-pill");
                else btn.classList.remove("btn-active-pill");
            });
            document.getElementById("header-tf").textContent = String(activeTfUi || "20M").toUpperCase();
            document.getElementById("header-parallel").textContent = String(activeParallelUi || 1) + "x";
        }

        function showToast(msg) {
            const c = document.getElementById("toast-container");
            const el = document.createElement("div");
            el.className = "toast";
            el.textContent = msg;
            c.appendChild(el);
            setTimeout(() => el.remove(), 3500);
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
                if (js.preset_applied && js.settings) {
                    applySettingsToForm(js.settings);
                    document.getElementById("settings-status").textContent = "Aktivovany 20M profil: TP 0.9% + TTP 0.25% + BE 0.50% + SL 1.2%";
                    showToast("TF: 20M (TP 0.9% + TTP aktivovane)");
                } else {
                    showToast("TF: " + activeTfUi);
                }
                refreshStatus();
            }
        }
        async function setParallel(n) {
            activeParallelUi = parseInt(n, 10);
            syncControlHighlights();
            const js = await postApi("/api/set-parallel/" + n);
            if (js.status === "success") { activeParallelUi = parseInt(js.max_parallel || n, 10); syncControlHighlights(); showToast("Paralelne: " + activeParallelUi + "x"); refreshStatus(); }
        }
        async function setBudget(a) {
            activeBudgetUi = parseInt(a, 10);
            syncControlHighlights();
            const js = await postApi("/api/set-budget/" + a);
            if (js.status === "success") { activeBudgetUi = parseInt(js.max_budget_cap || a, 10); syncControlHighlights(); showToast("Rozpocet: " + activeBudgetUi); refreshStatus(); }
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
                sar_start: parseFloat(document.getElementById("s-sar-start").value),
                sar_inc: parseFloat(document.getElementById("s-sar-inc").value),
                sar_max: parseFloat(document.getElementById("s-sar-max").value),
                only_confirmed: document.getElementById("s-only-confirmed").checked,
                strict_buy_sell_cycle: document.getElementById("s-strict-cycle").checked,
                use_atr_risk: document.getElementById("s-use-atr").checked,
                atr_len: parseInt(document.getElementById("s-atr-len").value, 10),
                atr_sl_mult: parseFloat(document.getElementById("s-atr-sl").value),
                tp_pct: parseFloat(document.getElementById("s-tp-pct").value),
                use_ttp: document.getElementById("s-use-ttp").checked,
                ttp_trail_pct: parseFloat(document.getElementById("s-ttp-trail").value),
                use_fixed_sl: document.getElementById("s-use-sl").checked,
                fixed_sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                use_trailing: document.getElementById("s-use-ts").checked,
                trail_pct: parseFloat(document.getElementById("s-ts-pct").value),
                use_breakeven: document.getElementById("s-use-be").checked,
                be_trigger_pct: parseFloat(document.getElementById("s-be-trig").value),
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
                document.getElementById("header-sar").textContent = js.settings.sar_start + " / " + js.settings.sar_inc + " / " + js.settings.sar_max;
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
                    actBody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>';
                } else {
                    actBody.innerHTML = keys.map((c) => {
                        const t = act[c];
                        const p = Number(t.live_pnl_pct || 0);
                        const u = Number(t.live_pnl_usdc || 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        let stTxt = "CAKA NA SAR SELL";
                        if (t.ttp_active && t.ttp_stop_price) {
                            stTxt = "TTP AKTIVNE (stop " + Number(t.ttp_stop_price).toFixed(4) + ")";
                        } else if (t.ttp_enabled && t.tp_price) {
                            stTxt = "TTP CAKA NA TP (" + Number(t.tp_price).toFixed(4) + ")";
                        } else if (t.be_active) {
                            stTxt = "BE AKTIVNE";
                        }
                        return '<tr><td><b>' + escapeHtml(t.market_pair) + '</b></td><td>' + Number(t.entry_price).toFixed(4) + '</td><td>' + Number(t.current_price).toFixed(4) + '</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + p.toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)</td><td>' + escapeHtml(stTxt) + '</td><td><button class="btn btn-mini btn-sell" onclick="sellSingleCoin(\'' + escapeHtml(c) + '\')">SELL</button></td></tr>';
                    }).join("");
                }

                const shBtn = document.getElementById("shadow-btn");
                if (shBtn) {
                    const shOn = Boolean(d.shadow_mode);
                    shBtn.textContent = "SHADOW: " + (shOn ? "ON" : "OFF");
                    shBtn.className = "btn " + (shOn ? "btn-active-pill" : "btn-off");
                }

                const sc = d.scanner || {};
                const topSymbols = Array.isArray(d.top_symbols) && d.top_symbols.length
                    ? d.top_symbols.slice(0, 20)
                    : Object.keys(sc).slice(0, 20).map((c) => (sc[c] && sc[c].symbol) || (c + "-USDC"));
                const cntBadge = document.getElementById("scanner-top20-count");
                if (cntBadge) {
                    cntBadge.textContent = "TOP " + topSymbols.length + " PÁROV (BEZ BTC/ETH)";
                }
                const scBody = document.getElementById("scanner-body");
                if (topSymbols.length) {
                    scBody.innerHTML = topSymbols.map((sym, idx) => {
                        const coinK = String(sym).split("-")[0].toUpperCase();
                        const x = sc[coinK] || {
                            symbol: sym,
                            price: 0,
                            sar_val: 0,
                            atr_val: 0,
                            sar_state: "CAKA NA SKEN",
                            cycle_state: (d.cycle_states && d.cycle_states[coinK]) || "READY_BUY",
                            status_color: "muted",
                            exec_signal: "CAKA NA SAR SKENER",
                            demo_unsupported: false,
                        };
                        const col = x.status_color || "muted";
                        const badgeCls = "badge badge-" + col;
                        const rowCls = col !== "muted" ? "row-" + col : "";
                        const sarStr = String(x.sar_state || "--");
                        const sarBadge = sarStr.includes("MODRY")
                            ? "badge badge-cyan"
                            : (sarStr.includes("CERVENY") ? "badge badge-red" : "badge badge-muted");
                        const demoTag = x.demo_unsupported ? ' <span class="badge badge-yellow">DEMO LIMIT</span>' : "";
                        return '<tr class="' + rowCls + '"><td style="color:var(--text-muted);">' + (idx + 1) + '</td><td><b>' + escapeHtml(x.symbol || sym) + '</b>' + demoTag + '</td><td>' + Number(x.price || 0).toFixed(4) + '</td><td>' + Number(x.sar_val || 0).toFixed(4) + '</td><td>' + Number(x.atr_val || 0).toFixed(4) + '</td><td><span class="' + sarBadge + '">' + escapeHtml(sarStr) + '</span></td><td><span class="badge badge-muted">' + escapeHtml(x.cycle_state || "") + '</span></td><td><span class="' + badgeCls + '">' + escapeHtml(x.exec_signal || x.signal || "CAKAJ") + '</span></td></tr>';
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
                        const sarBadge = String(g.sar_state || "").includes("MODRY") ? "badge badge-cyan" : "badge badge-red";
                        return '<tr class="' + rowCls + '"><td><b>' + escapeHtml(g.symbol) + '</b></td><td class="text-green">+' + Number(g.gain_24h_pct || 0).toFixed(2) + '%</td><td>' + Number(g.price || 0).toFixed(4) + '</td><td>' + Number(g.sar_val || 0).toFixed(4) + '</td><td><b>' + Number(g.ai_score || 0).toFixed(1) + '</b></td><td><span class="' + sarBadge + '">' + escapeHtml(g.sar_state || "--") + '</span></td><td><span class="' + badgeCls + '">' + escapeHtml(g.exec_signal || "") + '</span></td></tr>';
                    }).join("");
                }

                const logs = d.logs || [];
                const lBox = document.getElementById("logs-container");
                if (logs.length) lBox.innerHTML = logs.slice(0, 80).map((l) => '<div>' + escapeHtml(l) + '</div>').join("");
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
        "top_symbols": TOP_LIQUID_SYMBOLS[:TARGET_TOP_PAIRS_COUNT],
        "active_trades": ACTIVE_TRADES,
        "cycle_states": COIN_CYCLE_STATE,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:80],
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
