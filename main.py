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
CURRENT_STAGE = "STAV: Upravena Bjorgum strategia (TSI + RSI + T3 + SL/TP/BE) aktivna..."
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
    "tsi_short_len": 13,
    "tsi_long_len": 25,
    "tsi_sig_len": 13,
    "rsi_period": 14,
    "rsi_buy_min": 52.0,
    "rsi_buy_max": 75.0,
    "rsi_sell_max": 48.0,
    "t3_fast_len": 5,
    "t3_slow_len": 8,
    "t3_alpha": 0.7,
    "sl_enabled": True,
    "sl_pct": 1.20,
    "tp_enabled": True,
    "tp_pct": 1.80,
    "be_enabled": True,
    "be_trigger_pct": 0.90,
    "be_lock_pct": 0.15,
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


def calc_rsi_series(values: list[float], period: int = 14) -> list[float]:
    if not values:
        return []
    period = max(1, int(period))
    out = [50.0] * len(values)
    if len(values) <= period:
        return out
    gains = []
    losses = []
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    if avg_loss == 0.0:
        out[period] = 100.0 if avg_gain > 0.0 else 50.0
    else:
        rs = avg_gain / avg_loss
        out[period] = 100.0 - (100.0 / (1.0 + rs))
    for i in range(period + 1, len(values)):
        g = gains[i - 1]
        l = losses[i - 1]
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
        if avg_loss == 0.0:
            out[i] = 100.0 if avg_gain > 0.0 else 50.0
        else:
            rs = avg_gain / avg_loss
            out[i] = 100.0 - (100.0 / (1.0 + rs))
    return out


def calc_tsi_series(closes: list[float], short_len: int = 13, long_len: int = 25, sig_len: int = 13) -> tuple[list[float], list[float]]:
    n = len(closes)
    if n < 3:
        return [0.0] * n, [0.0] * n
    mom = [0.0] + [closes[i] - closes[i - 1] for i in range(1, n)]
    abs_mom = [abs(m) for m in mom]
    m1 = calc_ema_series(mom, long_len)
    m2 = calc_ema_series(m1, short_len)
    a1 = calc_ema_series(abs_mom, long_len)
    a2 = calc_ema_series(a1, short_len)
    tsi_vals = []
    for num, den in zip(m2, a2):
        tsi_vals.append(100.0 * (num / den) if abs(den) > 1e-12 else 0.0)
    sig_vals = calc_ema_series(tsi_vals, max(1, int(sig_len)))
    return tsi_vals, sig_vals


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


def evaluate_position_risk_exits(coin_key: str, current_price: float) -> tuple[bool, str]:
    """
    Vyhodnocuje nastavitelne pravidla SL / TP / BE pre otvorenu poziciu
    na zaklade cisteho PnL (po zapocitani simulovanych poplatkov).
    """
    if coin_key not in ACTIVE_TRADES or current_price <= 0.0:
        return False, ""
    trade = ACTIVE_TRADES[coin_key]
    entry_p = safe_float(trade.get("entry_price"), current_price)
    if entry_p <= 0.0:
        return False, ""

    invested = safe_float(trade.get("invested_usdc"), safe_float(trade.get("amount"), 0.0) * entry_p)
    gross_pnl_pct = ((current_price - entry_p) / entry_p) * 100.0
    gross_pnl_usdc = invested * (gross_pnl_pct / 100.0)
    curr_val_usdc = max(0.0, invested + gross_pnl_usdc)
    _, _, total_fee_u = calc_simulated_fee_metrics(invested, curr_val_usdc)
    net_pnl_usdc = gross_pnl_usdc - total_fee_u
    net_pnl_pct = (net_pnl_usdc / invested * 100.0) if invested > 0.0 else 0.0

    peak_net_pct = max(safe_float(trade.get("peak_net_pnl_pct"), net_pnl_pct), net_pnl_pct)
    trade["peak_net_pnl_pct"] = peak_net_pct

    # Break-Even (BE) ochrana po dosiahnuti prahu zisku
    be_enabled = bool(SETTINGS.get("be_enabled", True))
    be_trigger = safe_float(SETTINGS.get("be_trigger_pct"), 0.90)
    be_lock = safe_float(SETTINGS.get("be_lock_pct"), 0.15)
    if be_enabled and peak_net_pct >= be_trigger:
        trade["be_active"] = True

    if be_enabled and bool(trade.get("be_active", False)) and net_pnl_pct <= be_lock:
        return True, f"BE lock ({net_pnl_pct:+.2f}% <= {be_lock:+.2f}%)"

    # Take-Profit (TP)
    tp_enabled = bool(SETTINGS.get("tp_enabled", True))
    tp_pct = safe_float(SETTINGS.get("tp_pct"), 1.80)
    if tp_enabled and net_pnl_pct >= tp_pct:
        return True, f"TP ({net_pnl_pct:+.2f}% >= {tp_pct:+.2f}%)"

    # Stop-Loss (SL)
    sl_enabled = bool(SETTINGS.get("sl_enabled", True))
    sl_pct = abs(safe_float(SETTINGS.get("sl_pct"), 1.20))
    if sl_enabled and net_pnl_pct <= -sl_pct:
        return True, f"SL ({net_pnl_pct:+.2f}% <= -{sl_pct:.2f}%)"

    return False, ""


def evaluate_bjorgum_fib_strategy_sync(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    """
    Nova Upravena Bjorgum strategia (TSI + RSI + T3 trend filter na uzavretych svieckach)
    + nastavitelne vystupne pravidla SL / TP / BE.
    """
    global MARKET_SCANNER_CACHE
    coin_key = symbol.split("-")[0]

    try:
        res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={bar_tf}&limit=200")
        if res.get("code") != "0" or not res.get("data") or len(res["data"]) < 35:
            MARKET_SCANNER_CACHE[coin_key] = {
                "symbol": symbol,
                "price": 0.0,
                "t3_fast": 0.0,
                "rsi": 0.0,
                "tsi": 0.0,
                "tsl": 0.0,
                "ha_state": "CHYBA DAT",
                "t3_dir": "--",
                "status_color": "muted",
                "exec_signal": "CAKAJ",
                "signal": "NO_DATA",
                "is_green": False,
                "live_bar_ts": "",
            }
            return {"buy": False, "sell": False, "sell_reason": "", "last_closed_price": 0.0, "block_reason": "", "live_bar_ts": ""}

        candles = list(reversed(res["data"]))
        closed = candles[:-1]
        live_bar = candles[-1]
        live_bar_ts = str(live_bar[0]) if live_bar else ""
        current_price = safe_float(live_bar[4], 0.0)

        closes = [safe_float(c[4], 0.0) for c in closed if safe_float(c[4], 0.0) > 0.0]
        if len(closes) < 30:
            return {"buy": False, "sell": False, "sell_reason": "", "last_closed_price": 0.0, "block_reason": "", "live_bar_ts": live_bar_ts}

        last_closed_close = closes[-1]
        prev_closed_close = closes[-2]
        if current_price <= 0.0:
            current_price = last_closed_close

        tsi_short = max(1, int(SETTINGS.get("tsi_short_len", 13)))
        tsi_long = max(2, int(SETTINGS.get("tsi_long_len", 25)))
        tsi_sig = max(1, int(SETTINGS.get("tsi_sig_len", 13)))
        rsi_len = max(1, int(SETTINGS.get("rsi_period", 14)))
        rsi_buy_min = safe_float(SETTINGS.get("rsi_buy_min"), 52.0)
        rsi_buy_max = safe_float(SETTINGS.get("rsi_buy_max"), 75.0)
        rsi_sell_max = safe_float(SETTINGS.get("rsi_sell_max"), 48.0)

        fast_len = max(1, int(SETTINGS.get("t3_fast_len", 5)))
        slow_len = max(1, int(SETTINGS.get("t3_slow_len", 8)))
        alpha = max(0.05, min(0.99, safe_float(SETTINGS.get("t3_alpha"), 0.7)))

        tsi_list, tsl_list = calc_tsi_series(closes, short_len=tsi_short, long_len=tsi_long, sig_len=tsi_sig)
        rsi_list = calc_rsi_series(closes, period=rsi_len)
        t3_fast = calc_t3_series(closes, length=fast_len, alpha=alpha)
        t3_slow = calc_t3_series(closes, length=slow_len, alpha=alpha)

        tsi_now, tsi_prev = tsi_list[-1], tsi_list[-2]
        tsl_now, tsl_prev = tsl_list[-1], tsl_list[-2]
        rsi_now = rsi_list[-1]
        rsi_prev = rsi_list[-2]
        t3f_now = t3_fast[-1]
        t3s_now, t3s_prev = t3_slow[-1], t3_slow[-2]

        trm_bull = (tsi_now > tsl_now) and (rsi_now > rsi_buy_min)
        trm_cross_up = (
            ((tsi_prev <= tsl_prev and tsi_now > tsl_now) or (rsi_prev <= 50.0 and rsi_now > 50.0))
            and (tsi_now > tsl_now)
            and (rsi_now > 50.0)
        )
        trend_ok = (t3f_now >= t3s_now) and (t3s_now >= t3s_prev) and (last_closed_close > t3s_now)
        not_overbought = rsi_now < rsi_buy_max

        final_buy = bool(
            trm_bull
            and trend_ok
            and not_overbought
            and (trm_cross_up or (last_closed_close > prev_closed_close and tsi_now > tsi_prev))
        )

        block_reason = ""
        if not final_buy and rsi_now >= rsi_buy_max:
            block_reason = f"RSI {rsi_now:.0f}>={rsi_buy_max:.0f}"

        is_in_trade = coin_key in ACTIVE_TRADES
        risk_sell, risk_reason = evaluate_position_risk_exits(coin_key, current_price)
        trm_bear_exit = (tsi_now < tsl_now) and (rsi_now < rsi_sell_max)
        t3_breakdown = (last_closed_close < t3s_now) and (tsi_now < tsl_now)

        sell_signal = False
        sell_reason = ""
        if is_in_trade:
            if risk_sell:
                sell_signal = True
                sell_reason = risk_reason
            elif trm_bear_exit:
                sell_signal = True
                sell_reason = f"Bjorgum TRM Bear (RSI {rsi_now:.1f})"
            elif t3_breakdown:
                sell_signal = True
                sell_reason = "Prieraz pod T3 trend"

        be_tag = " · BE ON" if (is_in_trade and bool(ACTIVE_TRADES[coin_key].get("be_active", False))) else ""
        ha_lbl = f"RSI {rsi_now:.1f} | TSI {tsi_now:+.1f}/{tsl_now:+.1f}{be_tag}"
        t3_dir_txt = "T3 UP" if trend_ok else ("T3 SLOW UP" if t3s_now >= t3s_prev else "T3 DOLU")

        if is_in_trade:
            exec_sig = f"PREDAT ({sell_reason})" if sell_signal else f"V POZICII{be_tag}"
            status_color = "red" if sell_signal else ("cyan" if be_tag else "yellow")
            sig_code = "SELL" if sell_signal else ("BE" if be_tag else "HOLD")
        elif final_buy:
            exec_sig = "NAKUPIT (BJORGUM)"
            status_color = "green"
            sig_code = "BUY"
        elif block_reason:
            exec_sig = f"BLOK ({block_reason})"
            status_color = "red"
            sig_code = "BLOK"
        else:
            exec_sig = f"CAKAJ · {t3_dir_txt}"
            status_color = "muted"
            sig_code = "WAIT"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(current_price, 5),
            "t3_fast": round(t3f_now, 5),
            "rsi": round(rsi_now, 1),
            "tsi": round(tsi_now, 2),
            "tsl": round(tsl_now, 2),
            "ha_state": ha_lbl,
            "t3_dir": t3_dir_txt,
            "status_color": status_color,
            "exec_signal": exec_sig,
            "signal": sig_code,
            "is_green": final_buy,
            "live_bar_ts": live_bar_ts,
        }

        return {
            "buy": False if exit_only_for_active else final_buy,
            "sell": sell_signal,
            "sell_reason": sell_reason or "Bjorgum SELL signal",
            "last_closed_price": last_closed_close,
            "block_reason": block_reason,
            "live_bar_ts": live_bar_ts,
        }
    except Exception as e:
        log_event(f"Vynimka pri vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "last_closed_price": 0.0, "block_reason": "", "live_bar_ts": ""}


async def evaluate_bjorgum_fib_strategy(symbol: str, bar_tf: str = "15m", exit_only_for_active: bool = False) -> dict:
    return await asyncio.to_thread(evaluate_bjorgum_fib_strategy_sync, symbol, bar_tf, exit_only_for_active)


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


async def execute_autonomous_buy(okx_symbol: str, signal_close_price: float = 0.0, live_bar_ts: str = ""):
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
            log_event(f"Par {okx_symbol} odmietnuty v Demo rezime ({err_msg}) - pauza {int(DEMO_REJECTED_COOLDOWN_SEC // 60)} min.")
            return

        if live_bar_ts:
            LIVE_BAR_BUY_TRACKER[coin_name] = live_bar_ts

        coin_amount = float(formatted_sz)
        actual_spent_usdc = coin_amount * current_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

        ACTIVE_TRADES[coin_name] = {
            "entry_price": current_price,
            "current_price": current_price,
            "highest_price": current_price,
            "peak_net_pnl_pct": round(init_net_pct, 3),
            "be_active": False,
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
        save_persistent_data()

        log_event(
            f"NAKUP [Upraveny Bjorgum] [{CURRENT_TIMEFRAME}]: {okx_symbol} @ {current_price:.4f} {ACTIVE_BALANCE_CCY} | "
            f"Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}",
            persist=True,
        )
        send_telegram_msg(
            f"<b>NAKUP [Upraveny Bjorgum · TF: {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>Par:</b> {okx_symbol}\n"
            f"<b>Vstup:</b> {current_price:.4f}\n"
            f"<b>Investicia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}"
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
                CURRENT_STAGE = f"STAV: Bot aktivny ({CURRENT_TIMEFRAME} · Upraveny Bjorgum + SL/TP/BE · Max {SETTINGS.get('max_parallel', 4)}x). Cakam na signal..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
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

                risk_exit, risk_reason = evaluate_position_risk_exits(coin, current_price)
                if risk_exit:
                    log_event(f"OCHRANA POZICIE [{symbol}]: {risk_reason} -> odosielam predaj.")
                    await close_trade_position(coin, risk_reason)
                    continue

                sig = await evaluate_bjorgum_fib_strategy(symbol, bar_tf=tf_str, exit_only_for_active=True)
                if sig.get("sell", False):
                    sell_rsn = sig.get("sell_reason") or "Bjorgum SELL signal"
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
    log_event(f"Autonomny skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov (Upraveny Bjorgum + SL/TP/BE).")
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
                        signal_close_price=safe_float(sig.get("last_closed_price"), 0.0),
                        live_bar_ts=str(sig.get("live_bar_ts") or ""),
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
    regime_now, sideways_now = await get_market_regime_and_sideways(CURRENT_TIMEFRAME.lower())
    MARKET_REGIME = regime_now
    IS_SIDEWAYS_MARKET = sideways_now
    log_event(
        f"Autonomny APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · Upraveny Bjorgum + SL/TP/BE) spusteny | Stav: {STATE_FILE}",
        persist=True,
    )
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(f"APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · Upraveny Bjorgum + SL/TP/BE) pripraveny!")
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
        SETTINGS["tsi_short_len"] = max(1, min(100, int(p.get("tsi_short_len", SETTINGS["tsi_short_len"]))))
        SETTINGS["tsi_long_len"] = max(2, min(150, int(p.get("tsi_long_len", SETTINGS["tsi_long_len"]))))
        SETTINGS["tsi_sig_len"] = max(1, min(100, int(p.get("tsi_sig_len", SETTINGS["tsi_sig_len"]))))
        SETTINGS["rsi_period"] = max(2, min(100, int(p.get("rsi_period", SETTINGS["rsi_period"]))))
        SETTINGS["rsi_buy_min"] = max(1.0, min(95.0, float(p.get("rsi_buy_min", SETTINGS["rsi_buy_min"]))))
        SETTINGS["rsi_buy_max"] = max(10.0, min(99.0, float(p.get("rsi_buy_max", SETTINGS["rsi_buy_max"]))))
        SETTINGS["rsi_sell_max"] = max(1.0, min(95.0, float(p.get("rsi_sell_max", SETTINGS["rsi_sell_max"]))))
        SETTINGS["t3_fast_len"] = max(1, min(100, int(p.get("t3_fast_len", SETTINGS["t3_fast_len"]))))
        SETTINGS["t3_slow_len"] = max(1, min(100, int(p.get("t3_slow_len", SETTINGS["t3_slow_len"]))))
        SETTINGS["t3_alpha"] = max(0.05, min(0.99, float(p.get("t3_alpha", SETTINGS["t3_alpha"]))))

        SETTINGS["sl_enabled"] = bool(p.get("sl_enabled", SETTINGS["sl_enabled"]))
        SETTINGS["sl_pct"] = max(0.05, min(50.0, float(p.get("sl_pct", SETTINGS["sl_pct"]))))
        SETTINGS["tp_enabled"] = bool(p.get("tp_enabled", SETTINGS["tp_enabled"]))
        SETTINGS["tp_pct"] = max(0.05, min(100.0, float(p.get("tp_pct", SETTINGS["tp_pct"]))))
        SETTINGS["be_enabled"] = bool(p.get("be_enabled", SETTINGS["be_enabled"]))
        SETTINGS["be_trigger_pct"] = max(0.05, min(100.0, float(p.get("be_trigger_pct", SETTINGS["be_trigger_pct"]))))
        SETTINGS["be_lock_pct"] = max(-10.0, min(50.0, float(p.get("be_lock_pct", SETTINGS["be_lock_pct"]))))

        SETTINGS["reentry_cooldown_sec"] = max(0, min(86400, int(p.get("reentry_cooldown_sec", SETTINGS["reentry_cooldown_sec"]))))
        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))

        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event(
            f"Upravena Bjorgum strategia a SL/TP/BE ulozene | SL: {'ON' if SETTINGS['sl_enabled'] else 'OFF'} (-{SETTINGS['sl_pct']}%) | "
            f"TP: {'ON' if SETTINGS['tp_enabled'] else 'OFF'} (+{SETTINGS['tp_pct']}%) | "
            f"BE: {'ON' if SETTINGS['be_enabled'] else 'OFF'} (trig +{SETTINGS['be_trigger_pct']}%, lock {SETTINGS['be_lock_pct']:+.2f}%)",
            persist=True,
        )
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
            init_net_usdc = -total_fee_est
            init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

            ACTIVE_TRADES[coin_upper] = {
                "entry_price": current_price,
                "current_price": current_price,
                "highest_price": current_price,
                "peak_net_pnl_pct": round(init_net_pct, 3),
                "be_active": False,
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
    <title>APEX UPRAVENY BJORGUM + SL/TP/BE BOT</title>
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
        .container { max-width: 1400px; width: 100%; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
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
        .setting-input { background: #070d1b; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); border-radius: 5px; padding: 4px 7px; font-size: 0.68rem; width: 76px; text-align: right; }
        .setting-checkbox { width: 15px; height: 15px; accent-color: var(--accent-cyan); cursor: pointer; }
        .settings-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; border-top: 1px solid var(--border-subtle); padding-top: 11px; }
        .section-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
        .section-title { font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-secondary); font-family: var(--font-mono); }
        .table-scroll { max-height: 270px; overflow-y: auto; }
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
        @media (max-width: 1050px) { .settings-grid, .stats-grid { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 680px) { .settings-grid, .stats-grid { grid-template-columns: 1fr; } }
    </style>
</head>
<body>
    <div class="container">
        <header class="quantum-panel desk-header">
            <div class="header-top">
                <div class="brand">
                    <h1>APEX UPRAVENY BJORGUM + SL/TP/BE BOT</h1>
                    <div class="telemetry-strip">
                        <span>Zostatok: <b id="header-balance" class="telemetry-val">-- USDC</b></span>
                        <span>TF: <b id="header-tf" class="telemetry-val">{{ CURRENT_TIMEFRAME }}</b></span>
                        <span>Paralelne: <b id="header-parallel" class="telemetry-val-cyan">{{ SETTINGS.max_parallel }}x</b></span>
                        <span>SL / TP / BE: <b id="header-risk" class="telemetry-val-cyan">-{{ SETTINGS.sl_pct }}% / +{{ SETTINGS.tp_pct }}% / +{{ SETTINGS.be_trigger_pct }}%</b></span>
                    </div>
                </div>
                <div class="header-actions">
                    <div class="custom-buy-box">
                        <input type="text" id="custom-coin" class="custom-buy-input" placeholder="SOL">
                        <button class="btn btn-on btn-mini" onclick="manualBuyCustom()">BUY</button>
                    </div>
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
            <div class="section-header"><span class="section-title">Nastavenia upravenej Bjorgum strategie &amp; SL / TP / BE</span></div>
            <div class="quantum-panel settings-panel">
                <div class="settings-grid">
                    <div class="settings-group">
                        <div class="settings-group-title">1. Bjorgum TSI + RSI + T3</div>
                        <div class="setting-row"><label for="s-tsi-short">TSI Short</label><input type="number" id="s-tsi-short" class="setting-input" value="{{ SETTINGS.tsi_short_len }}"></div>
                        <div class="setting-row"><label for="s-tsi-long">TSI Long</label><input type="number" id="s-tsi-long" class="setting-input" value="{{ SETTINGS.tsi_long_len }}"></div>
                        <div class="setting-row"><label for="s-tsi-sig">TSI Signal</label><input type="number" id="s-tsi-sig" class="setting-input" value="{{ SETTINGS.tsi_sig_len }}"></div>
                        <div class="setting-row"><label for="s-rsi-len">RSI dlzka</label><input type="number" id="s-rsi-len" class="setting-input" value="{{ SETTINGS.rsi_period }}"></div>
                        <div class="setting-row"><label for="s-rsi-min">RSI BUY min (&gt;)</label><input type="number" id="s-rsi-min" class="setting-input" step="0.5" value="{{ SETTINGS.rsi_buy_min }}"></div>
                        <div class="setting-row"><label for="s-rsi-max">RSI BUY max (&lt;)</label><input type="number" id="s-rsi-max" class="setting-input" step="0.5" value="{{ SETTINGS.rsi_buy_max }}"></div>
                        <div class="setting-row"><label for="s-rsi-sell">RSI SELL max (&lt;)</label><input type="number" id="s-rsi-sell" class="setting-input" step="0.5" value="{{ SETTINGS.rsi_sell_max }}"></div>
                        <div class="setting-row"><label for="s-t3-fast">T3 Fast dlzka</label><input type="number" id="s-t3-fast" class="setting-input" value="{{ SETTINGS.t3_fast_len }}"></div>
                        <div class="setting-row"><label for="s-t3-slow">T3 Slow dlzka</label><input type="number" id="s-t3-slow" class="setting-input" value="{{ SETTINGS.t3_slow_len }}"></div>
                        <div class="setting-row"><label for="s-t3-alpha">T3 Alpha</label><input type="number" id="s-t3-alpha" class="setting-input" step="0.05" value="{{ SETTINGS.t3_alpha }}"></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">2. Stop-Loss / Take-Profit / Break-Even</div>
                        <div class="setting-row"><label for="s-sl-en">Stop-Loss (SL) zapnuty</label><input type="checkbox" id="s-sl-en" class="setting-checkbox" {% if SETTINGS.sl_enabled %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-sl-pct">SL prah (-%)</label><input type="number" id="s-sl-pct" class="setting-input" step="0.05" value="{{ SETTINGS.sl_pct }}"></div>
                        <div class="setting-row"><label for="s-tp-en">Take-Profit (TP) zapnuty</label><input type="checkbox" id="s-tp-en" class="setting-checkbox" {% if SETTINGS.tp_enabled %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-tp-pct">TP ciel (+%)</label><input type="number" id="s-tp-pct" class="setting-input" step="0.05" value="{{ SETTINGS.tp_pct }}"></div>
                        <div class="setting-row"><label for="s-be-en">Break-Even (BE) zapnuty</label><input type="checkbox" id="s-be-en" class="setting-checkbox" {% if SETTINGS.be_enabled %}checked{% endif %}></div>
                        <div class="setting-row"><label for="s-be-trig">BE aktivacia (+%)</label><input type="number" id="s-be-trig" class="setting-input" step="0.05" value="{{ SETTINGS.be_trigger_pct }}"></div>
                        <div class="setting-row"><label for="s-be-lock">BE uzamknuty PnL (%)</label><input type="number" id="s-be-lock" class="setting-input" step="0.05" value="{{ SETTINGS.be_lock_pct }}"></div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">3. Motor &amp; Poplatky</div>
                        <div class="setting-row"><label for="s-cooldown">Pauza po predaji (s)</label><input type="number" id="s-cooldown" class="setting-input" value="{{ SETTINGS.reentry_cooldown_sec }}"></div>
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
                    <thead><tr><th>Par</th><th>Vstup</th><th>Aktualna</th><th>Investicia</th><th>Cisty PnL</th><th>Ochrana SL/TP/BE</th><th>Akcia</th></tr></thead>
                    <tbody id="active-trades-body"><tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr></tbody>
                </table>
            </div>
        </section>

        <section>
            <div class="section-header"><span class="section-title">Skener parov (Upraveny Bjorgum · TSI + RSI + T3)</span></div>
            <div class="quantum-panel table-scroll">
                <table>
                    <thead><tr><th>Par</th><th>Cena</th><th>RSI</th><th>TSI / Signal</th><th>T3 Stav</th><th>Signal</th></tr></thead>
                    <tbody id="scanner-body"><tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Nacitavam data...</td></tr></tbody>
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
                    <thead><tr><th>Cas</th><th>Par</th><th>Dovod</th><th>Cisty PnL</th><th>Poplatky</th></tr></thead>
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
                btn.classList.toggle("btn-active-pill", bTf === String(activeTfUi || "").toUpperCase());
            });
            document.querySelectorAll(".parallel-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                btn.classList.toggle("btn-active-pill", bVal === parseInt(activeParallelUi || 0, 10));
            });
            document.querySelectorAll(".budget-btn").forEach((btn) => {
                const bVal = parseInt(btn.getAttribute("data-val") || "0", 10);
                btn.classList.toggle("btn-active-pill", bVal === parseInt(activeBudgetUi || 0, 10));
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
                tsi_short_len: parseInt(document.getElementById("s-tsi-short").value, 10),
                tsi_long_len: parseInt(document.getElementById("s-tsi-long").value, 10),
                tsi_sig_len: parseInt(document.getElementById("s-tsi-sig").value, 10),
                rsi_period: parseInt(document.getElementById("s-rsi-len").value, 10),
                rsi_buy_min: parseFloat(document.getElementById("s-rsi-min").value),
                rsi_buy_max: parseFloat(document.getElementById("s-rsi-max").value),
                rsi_sell_max: parseFloat(document.getElementById("s-rsi-sell").value),
                t3_fast_len: parseInt(document.getElementById("s-t3-fast").value, 10),
                t3_slow_len: parseInt(document.getElementById("s-t3-slow").value, 10),
                t3_alpha: parseFloat(document.getElementById("s-t3-alpha").value),
                sl_enabled: document.getElementById("s-sl-en").checked,
                sl_pct: parseFloat(document.getElementById("s-sl-pct").value),
                tp_enabled: document.getElementById("s-tp-en").checked,
                tp_pct: parseFloat(document.getElementById("s-tp-pct").value),
                be_enabled: document.getElementById("s-be-en").checked,
                be_trigger_pct: parseFloat(document.getElementById("s-be-trig").value),
                be_lock_pct: parseFloat(document.getElementById("s-be-lock").value),
                reentry_cooldown_sec: parseInt(document.getElementById("s-cooldown").value, 10),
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
                const s = js.settings || {};
                document.getElementById("header-risk").textContent = "-" + s.sl_pct + "% / +" + s.tp_pct + "% / +" + s.be_trigger_pct + "%";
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
                    actBody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne otvorene pozicie.</td></tr>';
                } else {
                    actBody.innerHTML = keys.map((c) => {
                        const t = act[c];
                        const p = Number(t.live_pnl_pct || 0);
                        const u = Number(t.live_pnl_usdc || 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        const stTxt = t.be_active ? "BE AKTIVNY" : ("Peak " + Number(t.peak_net_pnl_pct || p).toFixed(2) + "%");
                        return '<tr><td><b>' + escapeHtml(t.market_pair) + '</b></td><td>' + Number(t.entry_price).toFixed(4) + '</td><td>' + Number(t.current_price).toFixed(4) + '</td><td>' + Number(t.invested_usdc || 0).toFixed(2) + ' $</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + p.toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)</td><td>' + escapeHtml(stTxt) + '</td><td><button class="btn btn-mini btn-sell" onclick="sellSingleCoin('' + escapeHtml(c) + '')">SELL</button></td></tr>';
                    }).join("");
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
                        const tsiTxt = (Number(x.tsi || 0) >= 0 ? "+" : "") + Number(x.tsi || 0).toFixed(1) + " / " + (Number(x.tsl || 0) >= 0 ? "+" : "") + Number(x.tsl || 0).toFixed(1);
                        return '<tr class="' + rowCls + '"><td><b>' + escapeHtml(x.symbol) + '</b></td><td>' + Number(x.price || 0).toFixed(4) + '</td><td>' + Number(x.rsi || 0).toFixed(1) + '</td><td>' + escapeHtml(tsiTxt) + '</td><td><span class="badge badge-muted">' + escapeHtml(x.t3_dir || "--") + '</span></td><td><span class="' + badgeCls + '">' + escapeHtml(x.exec_signal || x.signal) + '</span></td></tr>';
                    }).join("");
                }

                const hist = d.history || [];
                const hBody = document.getElementById("history-body");
                if (hist.length) {
                    hBody.innerHTML = hist.slice(0, 30).map((h) => {
                        const u = Number(h.pnl_usdc || 0);
                        const cls = u >= 0 ? "text-green" : "text-red";
                        return '<tr><td>' + escapeHtml(h.time) + '</td><td><b>' + escapeHtml(h.symbol) + '</b></td><td>' + escapeHtml(h.reason) + '</td><td class="' + cls + '">' + (u >= 0 ? "+" : "") + Number(h.pnl_pct || 0).toFixed(2) + '% (' + (u >= 0 ? "+" : "") + u.toFixed(2) + ' $)</td><td>-' + Number(h.fee_usdc || 0).toFixed(2) + ' $</td></tr>';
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
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:40],
        "logs": SYSTEM_LOGS[:80],
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
