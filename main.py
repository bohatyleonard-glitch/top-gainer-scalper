import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
import pickle
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Template
from sklearn.ensemble import HistGradientBoostingClassifier
import uvicorn


def _load_local_env_file(env_path: str = ".env"):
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

# --- OKX KLUCE & KONFIGURACIA ---
OKX_API_KEY = os.getenv("OKX_API_KEY", "").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

_env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
OKX_DEMO_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or "www.okx.com" in _env_demo_url) else _env_demo_url
OKX_PUBLIC_URL = os.getenv("OKX_PUBLIC_URL", "https://www.okx.com").strip().rstrip("/")
OKX_SIMULATED = os.getenv("OKX_SIMULATED", "1").strip()


def _resolve_data_dir() -> str:
    try:
        os.makedirs("/var/data", exist_ok=True)
        test_p = "/var/data/.write_test"
        with open(test_p, "w", encoding="utf-8") as tf:
            tf.write("ok")
        os.remove(test_p)
        return "/var/data"
    except Exception:
        return "."


DATA_DIR = _resolve_data_dir()
STATE_FILE = os.path.join(DATA_DIR, "apex_mtf_macd_ai_state.json")
MODEL_FILE = os.path.join(DATA_DIR, "apex_mtf_macd_hgb_model.pkl")

# Mapovanie nizsieho TF -> vyssi potvrdeny TF
MTF_HIGHER_MAP = {
    "5m": "30m",
    "15m": "1H",
    "30m": "4H",
    "1H": "4H",
}

EXCLUDED_SYMBOLS = {
    "BTC-USDC", "ETH-USDC", "USDT-USDC", "DAI-USDC", "FDUSD-USDC",
    "ZEC-USDC", "ENA-USDC", "LIT-USDC", "CT-USDC",
    "XMSTR-USDC", "XSOXL-USDC", "XANT-USDC", "XQQQ-USDC", "XSPCX-USDC", "XSNDK-USDC",
    "HYPE-USDC", "TAO-USDC", "XRP-USDC", "XNVDA-USDC", "RENDER-USDC", "XVID-USDC", "PEPE-USDC", "XSKHY-USDC",
}

INITIAL_TOP_SYMBOLS = [
    "SOL-USDC", "SUI-USDC", "DOGE-USDC", "ADA-USDC",
    "AVAX-USDC", "LINK-USDC", "TON-USDC", "NEAR-USDC",
    "APT-USDC", "TRX-USDC", "LTC-USDC", "AAVE-USDC",
    "UNI-USDC", "POL-USDC", "TIA-USDC", "WIF-USDC",
    "ARB-USDC", "OP-USDC", "INJ-USDC", "SEI-USDC",
]
TOP_LIQUID_SYMBOLS: list[str] = [s for s in INITIAL_TOP_SYMBOLS if s not in EXCLUDED_SYMBOLS][:20]

IS_BOT_ACTIVE = True
CURRENT_TIMEFRAME = "30m"
CURRENT_STAGE = "Inicializacia MTF MACD + ML (HistGradientBoosting)..."
ACTIVE_BALANCE_CCY = "USDC"
_BALANCE_CACHE: dict[str, tuple[float, float, str]] = {}

ACTIVE_TRADES: dict[str, dict] = {}
LAST_TRADE_TIME: dict[str, float] = {}
DEMO_REJECTED_COOLDOWN: dict[str, float] = {}
CLOSED_TRADES_HISTORY: list[dict] = []
MARKET_SCANNER_CACHE: dict[str, dict] = {}
SYSTEM_LOG_ENTRIES: list[dict] = []

# Cache pre modely trenovane pre konkretny symbol + TF
ML_MODELS_CACHE: dict[str, dict] = {}
trade_lock = asyncio.Lock()

SETTINGS = {
    "max_parallel": 3,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "ai_min_prob": 58.0,          # Minimalna predikovana pravdepodobnost ML modelu (v %)
    "ai_horizon_bars": 4,         # Na kolko sviecok dopredu sa model uci predikovat ziskovy pohyb
    "ai_target_gain_pct": 0.90,   # Cielovy pohyb ceny (po zapocitani poplatkov) pre pozitivnu triedu y=1
    "ai_retrain_sec": 3600,       # Automaticke pretrenovanie modelu kazdu hodinu na novych datach
    "tp_pct": 2.20,
    "ttp_trail_pct": 0.65,
    "be_trigger_pct": 0.90,
    "fixed_sl_pct": 1.80,
    "atr_sl_mult": 1.8,
    "taker_fee_pct": 0.05,
    "reentry_cooldown_sec": 300,
    "anti_whipsaw_sec": 600,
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


def log_event(msg: str, persist: bool = False):
    line = f"[{get_sk_time_str()}] {msg}"
    SYSTEM_LOG_ENTRIES.insert(0, {"ts": time.time(), "line": line})
    if len(SYSTEM_LOG_ENTRIES) > 250:
        del SYSTEM_LOG_ENTRIES[250:]
    print(line, flush=True)
    if persist:
        save_persistent_data()


def send_telegram_msg(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:
        pass


def save_persistent_data():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        payload = {
            "timeframe": CURRENT_TIMEFRAME,
            "settings": SETTINGS,
            "active_trades": ACTIVE_TRADES,
            "history": CLOSED_TRADES_HISTORY[:150],
            "logs": SYSTEM_LOG_ENTRIES[:120],
        }
        tmp = f"{STATE_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def load_persistent_data():
    global CURRENT_TIMEFRAME
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, dict):
                tf = str(payload.get("timeframe", "30m"))
                if tf in MTF_HIGHER_MAP:
                    CURRENT_TIMEFRAME = tf
                if isinstance(payload.get("settings"), dict):
                    for k, v in payload["settings"].items():
                        if k in SETTINGS:
                            SETTINGS[k] = v
                if isinstance(payload.get("active_trades"), dict):
                    ACTIVE_TRADES.clear()
                    ACTIVE_TRADES.update(payload["active_trades"])
                if isinstance(payload.get("history"), list):
                    CLOSED_TRADES_HISTORY[:] = payload["history"][:150]
                if isinstance(payload.get("logs"), list):
                    SYSTEM_LOG_ENTRIES[:] = payload["logs"][:120]
    except Exception:
        pass
    try:
        if os.path.exists(MODEL_FILE):
            with open(MODEL_FILE, "rb") as mf:
                loaded = pickle.load(mf)
                if isinstance(loaded, dict):
                    ML_MODELS_CACHE.update(loaded)
    except Exception:
        pass


def save_ml_models():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = f"{MODEL_FILE}.tmp"
        with open(tmp, "wb") as mf:
            pickle.dump(ML_MODELS_CACHE, mf)
        os.replace(tmp, MODEL_FILE)
    except Exception:
        pass


# =========================================================
# OKX API KLIENT
# =========================================================

def _http_get_json_sync(url: str) -> dict:
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"code": "-1", "msg": str(e), "data": []}


def okx_public_request_sync(path_and_query: str) -> dict:
    for base in [OKX_PUBLIC_URL, "https://www.okx.com", "https://aws.okx.com"]:
        b = base.strip().rstrip("/")
        if not b:
            continue
        res = _http_get_json_sync(f"{b}{path_and_query}")
        if res.get("code") == "0" and res.get("data"):
            return res
    return {"code": "-1", "msg": "OKX public API nedostupne", "data": []}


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


def okx_request_sync(method: str, request_path: str, body: str = "") -> dict:
    if not OKX_API_KEY or not OKX_SECRET or not OKX_PASSPHRASE:
        return {"code": "-1", "msg": "Chybaju OKX API kluce v .env", "data": []}
    for base in [OKX_DEMO_BASE_URL, "https://www.okx.com", "https://eea.okx.com"]:
        b = base.strip().rstrip("/")
        if not b:
            continue
        try:
            req = urllib.request.Request(
                f"{b}{request_path}",
                data=body.encode("utf-8") if body else None,
                headers=_build_okx_auth_headers(method, request_path, body),
                method=method.upper(),
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            if parsed.get("code") == "0":
                return parsed
            return parsed
        except urllib.error.HTTPError as e:
            if e.code == 503:
                continue
            return {"code": str(e.code), "msg": f"HTTP {e.code}", "data": []}
        except Exception:
            continue
    return {"code": "-1", "msg": "OKX private API nedostupne", "data": []}


async def okx_request(method: str, request_path: str, body: str = "") -> dict:
    return await asyncio.to_thread(okx_request_sync, method, request_path, body)


def fetch_account_capital_sync(ccy: str = "USDC") -> float:
    global ACTIVE_BALANCE_CCY
    now_ts = time.time()
    cached = _BALANCE_CACHE.get(ccy)
    if cached and (now_ts - cached[0]) < 15.0:
        ACTIVE_BALANCE_CCY = cached[2]
        return cached[1]
    res = okx_request_sync("GET", "/api/v5/account/balance")
    if res.get("code") == "0":
        bals = {}
        for acc in res.get("data", []):
            for item in acc.get("details", []):
                ic = str(item.get("ccy", "")).upper()
                bals[ic] = max(safe_float(item.get("availBal")), safe_float(item.get("cashBal")))
        for candidate in [ccy, "USDC", "USDT"]:
            if bals.get(candidate, 0.0) > 0:
                ACTIVE_BALANCE_CCY = candidate
                _BALANCE_CACHE[ccy] = (now_ts, bals[candidate], candidate)
                return bals[candidate]
    return cached[1] if cached else 0.0


async def fetch_account_capital(ccy: str = "USDC") -> float:
    return await asyncio.to_thread(fetch_account_capital_sync, ccy)


async def fetch_order_fill_details(inst_id: str, ord_id: str, fallback_p: float, fallback_sz: float) -> tuple[float, float, float]:
    if not ord_id:
        return fallback_p, fallback_sz, 0.0
    for i in range(4):
        await asyncio.sleep(0.25 if i == 0 else 0.45)
        res = await okx_request("GET", f"/api/v5/trade/order?instId={urllib.parse.quote(inst_id)}&ordId={urllib.parse.quote(ord_id)}")
        if res.get("code") == "0" and res.get("data"):
            d = res["data"][0]
            avg_px = safe_float(d.get("avgPx"))
            fill_sz = safe_float(d.get("accFillSz"))
            fee = abs(safe_float(d.get("fee")))
            if avg_px > 0 and fill_sz > 0 and str(d.get("state", "")).lower() in {"filled", "partially_filled"}:
                return avg_px, fill_sz, fee
    return fallback_p, fallback_sz, 0.0


def get_instrument_rules_sync(inst_id: str) -> tuple[float, float]:
    res = okx_public_request_sync(f"/api/v5/public/instruments?instType=SPOT&instId={inst_id}")
    if res.get("code") == "0" and res.get("data"):
        d = res["data"][0]
        return max(1e-8, safe_float(d.get("lotSz"), 0.01)), max(1e-8, safe_float(d.get("minSz"), 0.01))
    return 0.01, 0.01


def format_amount(raw_amount: float, lot_sz: float, min_sz: float) -> str | None:
    if raw_amount < min_sz or lot_sz <= 0:
        return None
    amt = math.floor(raw_amount / lot_sz) * lot_sz
    if amt < min_sz:
        return None
    lot_str = f"{lot_sz:.10f}".rstrip("0").rstrip(".")
    decimals = len(lot_str.split(".")[1]) if "." in lot_str else 0
    return f"{amt:.{decimals}f}"


# =========================================================
# MATEMATIKA INDIKATOROV (MULTI-TF MACD + FEATURE ENGINEERING)
# =========================================================

def ema_np(arr: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (max(1, int(span)) + 1.0)
    out = np.empty_like(arr, dtype=np.float64)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def compute_macd_arrays(closes: np.ndarray, fast: int = 12, slow: int = 26, sig: int = 9):
    ema_f = ema_np(closes, fast)
    ema_s = ema_np(closes, slow)
    macd_line = ema_f - ema_s
    signal_line = ema_np(macd_line, sig)
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def compute_atr_array(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    tr = np.zeros(n, dtype=np.float64)
    tr[0] = highs[0] - lows[0]
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
    return ema_np(tr, period)


def compute_rsi_array(closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    deltas = np.diff(closes, prepend=closes[0])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_g = ema_np(gains, period)
    avg_l = ema_np(losses, period)
    rs = np.where(avg_l > 1e-12, avg_g / avg_l, 100.0)
    return 100.0 - (100.0 / (1.0 + rs))


def build_mtf_feature_matrix(
    ltf_candles: list,
    htf_candles: list,
    fast: int = 12,
    slow: int = 26,
    sig: int = 9,
) -> tuple[np.ndarray, np.ndarray, list[int], dict]:
    """
    Vytvori bez-repaintingovy Multi-Timeframe dataset:
    Kazda uzavreta sviecka LTF[i] pouziva IBA poslednu UZAVRETU sviecku HTF,
    ktorej cas ukoncenia <= cas ukoncenia LTF[i] (ziadny lookahead bias!).
    """
    # OKX vracia sviecky od najnovsej -> otocime chronologicky a zahodime poslednu neuzavretu
    ltf = list(reversed(ltf_candles))[:-1]
    htf = list(reversed(htf_candles))[:-1]

    if len(ltf) < 60 or len(htf) < 40:
        return np.empty((0, 12)), np.empty(0), [], {}

    ltf_ts = np.array([int(safe_float(c[0])) for c in ltf], dtype=np.int64)
    ltf_o = np.array([safe_float(c[1]) for c in ltf], dtype=np.float64)
    ltf_h = np.array([safe_float(c[2]) for c in ltf], dtype=np.float64)
    ltf_l = np.array([safe_float(c[3]) for c in ltf], dtype=np.float64)
    ltf_c = np.array([safe_float(c[4]) for c in ltf], dtype=np.float64)
    ltf_v = np.array([safe_float(c[5]) for c in ltf], dtype=np.float64)

    htf_ts = np.array([int(safe_float(c[0])) for c in htf], dtype=np.int64)
    htf_c = np.array([safe_float(c[4]) for c in htf], dtype=np.float64)

    # Odhad dlzky sviecky v ms pre zarovnanie podla casu uzavretia sviecky
    ltf_bar_ms = int(np.median(np.diff(ltf_ts))) if len(ltf_ts) > 2 else 1_800_000
    htf_bar_ms = int(np.median(np.diff(htf_ts))) if len(htf_ts) > 2 else 14_400_000

    ltf_macd, ltf_sig, ltf_hist = compute_macd_arrays(ltf_c, fast, slow, sig)
    htf_macd, htf_sig, htf_hist = compute_macd_arrays(htf_c, fast, slow, sig)

    atr = compute_atr_array(ltf_h, ltf_l, ltf_c, 14)
    rsi = compute_rsi_array(ltf_c, 14)
    ema20 = ema_np(ltf_c, 20)
    ema50 = ema_np(ltf_c, 50)
    vol_ma = ema_np(ltf_v, 20)

    X_rows = []
    valid_indices = []
    latest_diag = {}

    for i in range(35, len(ltf_c)):
        close_time_ltf = ltf_ts[i] + ltf_bar_ms
        # Najdi poslednu HTF sviecku, ktora uz bola v case close_time_ltf uzavreta
        htf_close_times = htf_ts + htf_bar_ms
        pos = int(np.searchsorted(htf_close_times, close_time_ltf, side="right")) - 1
        if pos < 30:
            continue

        px = max(ltf_c[i], 1e-9)
        # Normalizovane priznaky nezavisle od absolutnej ceny coinu (v %)
        f_ltf_macd_pct = (ltf_macd[i] / px) * 100.0
        f_ltf_hist_pct = (ltf_hist[i] / px) * 100.0
        f_ltf_hist_slope = ((ltf_hist[i] - ltf_hist[i - 1]) / px) * 100.0
        f_ltf_hist_accel = ((ltf_hist[i] - 2.0 * ltf_hist[i - 1] + ltf_hist[i - 2]) / px) * 100.0

        h_px = max(htf_c[pos], 1e-9)
        f_htf_macd_pct = (htf_macd[pos] / h_px) * 100.0
        f_htf_hist_pct = (htf_hist[pos] / h_px) * 100.0
        f_htf_hist_slope = ((htf_hist[pos] - htf_hist[pos - 1]) / h_px) * 100.0

        f_atr_pct = (atr[i] / px) * 100.0
        f_rsi = rsi[i]
        f_ema_spread_pct = ((ema20[i] - ema50[i]) / px) * 100.0
        f_vol_ratio = (ltf_v[i] / max(vol_ma[i], 1e-9))
        f_body_pct = ((ltf_c[i] - ltf_o[i]) / px) * 100.0

        row = [
            f_ltf_macd_pct,
            f_ltf_hist_pct,
            f_ltf_hist_slope,
            f_ltf_hist_accel,
            f_htf_macd_pct,
            f_htf_hist_pct,
            f_htf_hist_slope,
            f_atr_pct,
            f_rsi,
            f_ema_spread_pct,
            f_vol_ratio,
            f_body_pct,
        ]
        X_rows.append(row)
        valid_indices.append(i)

        if i == len(ltf_c) - 1:
            # Klasicke MTF MACD trigger pravidlo pre aktualnu sviecku:
            # LTF MACD prekrizil Signal nahor ALEBO LTF histogram sa otaca z minusu nahor,
            # pricom HTF histogram rastie alebo je kladny.
            ltf_cross_up = (ltf_macd[i] > ltf_sig[i]) and (ltf_macd[i - 1] <= ltf_sig[i - 1])
            ltf_hist_turn_up = (ltf_hist[i] > ltf_hist[i - 1]) and (ltf_hist[i - 1] <= ltf_hist[i - 2]) and (ltf_macd[i] > ltf_sig[i] * 0.98)
            htf_bullish = (htf_hist[pos] > htf_hist[pos - 1]) or (htf_macd[pos] > htf_sig[pos])
            ltf_bearish_exit = (ltf_macd[i] < ltf_sig[i]) and (ltf_hist[i] < ltf_hist[i - 1])

            latest_diag = {
                "close_price": float(ltf_c[i]),
                "atr_val": float(atr[i]),
                "ltf_macd": float(ltf_macd[i]),
                "ltf_sig": float(ltf_sig[i]),
                "ltf_hist": float(ltf_hist[i]),
                "htf_macd": float(htf_macd[pos]),
                "htf_sig": float(htf_sig[pos]),
                "htf_hist": float(htf_hist[pos]),
                "rsi": float(rsi[i]),
                "mtf_trigger_buy": bool((ltf_cross_up or ltf_hist_turn_up) and htf_bullish),
                "mtf_trigger_sell": bool(ltf_bearish_exit),
                "htf_bullish": bool(htf_bullish),
            }

    if not X_rows:
        return np.empty((0, 12)), np.empty(0), [], latest_diag

    return np.array(X_rows, dtype=np.float64), ltf_c, valid_indices, latest_diag


# =========================================================
# SKUTOCNE STROJOVE UCENIE (WALK-FORWARD HISTGRADIENTBOOSTING)
# =========================================================

def train_and_evaluate_ml_model_sync(symbol: str, ltf_str: str, ltf_candles: list, htf_candles: list) -> dict | None:
    """
    Natrenuje gradient-boosted rozhodovacie stromy (HistGradientBoostingClassifier)
    na historickych MTF MACD priznakoch daneho paru a overi presnost na out-of-sample validacii.
    """
    fast = int(SETTINGS.get("macd_fast", 12))
    slow = int(SETTINGS.get("macd_slow", 26))
    sig = int(SETTINGS.get("macd_signal", 9))
    horizon = max(2, int(SETTINGS.get("ai_horizon_bars", 4)))
    target_gain = safe_float(SETTINGS.get("ai_target_gain_pct"), 0.90) / 100.0

    X_all, closes, valid_idx, latest_diag = build_mtf_feature_matrix(ltf_candles, htf_candles, fast, slow, sig)
    if len(X_all) < 90:
        return None

    # Vytvorenie cielovej premennej y (1 = cena v horizonte N sviecok dosiahla cisty zisk >= target_gain)
    X_train_list = []
    y_train_list = []
    for row_i, bar_i in enumerate(valid_idx):
        if bar_i + horizon >= len(closes):
            continue
        entry_c = closes[bar_i]
        future_max = float(np.max(closes[bar_i + 1 : bar_i + horizon + 1]))
        ret = (future_max - entry_c) / max(entry_c, 1e-9)
        X_train_list.append(X_all[row_i])
        y_train_list.append(1 if ret >= target_gain else 0)

    if len(X_train_list) < 80:
        return None

    X_ds = np.array(X_train_list, dtype=np.float64)
    y_ds = np.array(y_train_list, dtype=np.int32)

    # Kontrola, ci su v datach obe triedy (0 aj 1)
    if len(np.unique(y_ds)) < 2:
        return None

    # Chronologicky split 80% trening / 20% out-of-sample validacia (ziadne nahodne miesanie!)
    split_idx = int(len(X_ds) * 0.80)
    X_tr, y_tr = X_ds[:split_idx], y_ds[:split_idx]
    X_val, y_val = X_ds[split_idx:], y_ds[split_idx:]

    if len(np.unique(y_tr)) < 2:
        return None

    clf = HistGradientBoostingClassifier(
        max_iter=120,
        learning_rate=0.05,
        max_depth=4,
        min_samples_leaf=12,
        l2_regularization=1.0,
        random_state=42,
    )
    clf.fit(X_tr, y_tr)

    # Out-of-sample validacia presnosti na nepoznanych datach
    val_probs = clf.predict_proba(X_val)[:, 1]
    val_preds = (val_probs >= 0.55).astype(np.int32)
    if np.sum(val_preds) > 0:
        oos_precision = float(np.mean(y_val[val_preds == 1] == 1) * 100.0)
    else:
        oos_precision = float(np.mean((val_probs >= 0.5).astype(np.int32) == y_val) * 100.0)

    # Dotrenovanie finalneho modelu na vsetkych dostupnych uzavretych datach pre zivu predikciu
    final_clf = HistGradientBoostingClassifier(
        max_iter=120,
        learning_rate=0.05,
        max_depth=4,
        min_samples_leaf=12,
        l2_regularization=1.0,
        random_state=42,
    )
    final_clf.fit(X_ds, y_ds)

    model_bundle = {
        "model": final_clf,
        "trained_ts": time.time(),
        "samples": len(X_ds),
        "pos_rate": round(float(np.mean(y_ds) * 100.0), 1),
        "oos_precision": round(oos_precision, 1),
    }
    cache_key = f"{symbol}:{ltf_str}"
    ML_MODELS_CACHE[cache_key] = model_bundle
    save_ml_models()
    return model_bundle


def evaluate_mtf_macd_ai_sync(symbol: str, ltf_str: str = "30m") -> dict:
    coin_key = symbol.split("-")[0].upper()
    htf_str = MTF_HIGHER_MAP.get(ltf_str, "4H")

    ltf_res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={ltf_str}&limit=300")
    htf_res = okx_public_request_sync(f"/api/v5/market/candles?instId={symbol}&bar={htf_str}&limit=200")

    if ltf_res.get("code") != "0" or htf_res.get("code") != "0" or len(ltf_res.get("data", [])) < 80 or len(htf_res.get("data", [])) < 50:
        return {"buy": False, "sell": False, "ai_prob": 0.0}

    ltf_candles = ltf_res["data"]
    htf_candles = htf_res["data"]
    live_tick_price = safe_float(ltf_candles[0][4], 0.0)

    fast = int(SETTINGS.get("macd_fast", 12))
    slow = int(SETTINGS.get("macd_slow", 26))
    sig = int(SETTINGS.get("macd_signal", 9))

    X_all, _, _, latest_diag = build_mtf_feature_matrix(ltf_candles, htf_candles, fast, slow, sig)
    if len(X_all) == 0 or not latest_diag:
        return {"buy": False, "sell": False, "ai_prob": 0.0}

    cache_key = f"{symbol}:{ltf_str}"
    bundle = ML_MODELS_CACHE.get(cache_key)
    retrain_sec = safe_float(SETTINGS.get("ai_retrain_sec"), 3600.0)

    if bundle is None or (time.time() - safe_float(bundle.get("trained_ts"), 0.0)) >= retrain_sec:
        bundle = train_and_evaluate_ml_model_sync(symbol, ltf_str, ltf_candles, htf_candles)

    if bundle and "model" in bundle:
        prob_up = float(bundle["model"].predict_proba(X_all[-1].reshape(1, -1))[0, 1] * 100.0)
        oos_prec = safe_float(bundle.get("oos_precision"), 50.0)
        samples_cnt = int(bundle.get("samples", 0))
    else:
        prob_up = 0.0
        oos_prec = 0.0
        samples_cnt = 0

    min_prob = safe_float(SETTINGS.get("ai_min_prob"), 58.0)
    mtf_buy = bool(latest_diag.get("mtf_trigger_buy", False))
    mtf_sell = bool(latest_diag.get("mtf_trigger_sell", False))

    # Vstup vyzaduje SUHLAS Multi-TF MACD aj ML modelu (pravdepodobnost >= ai_min_prob a OOS presnost >= 48%)
    final_buy = mtf_buy and (prob_up >= min_prob) and (oos_prec >= 48.0)

    ltf_dir = "BULL" if latest_diag["ltf_macd"] > latest_diag["ltf_sig"] else "BEAR"
    htf_dir = "BULL" if latest_diag["htf_bullish"] else "BEAR"

    if coin_key in ACTIVE_TRADES:
        sig_label = "SELL (MTF MACD)" if mtf_sell else "DRZ (POZICIA)"
    elif final_buy:
        sig_label = f"BUY (ML {prob_up:.0f}%)"
    elif mtf_buy:
        sig_label = f"AI BLOK ({prob_up:.0f}% < {min_prob:.0f}%)"
    else:
        sig_label = f"CAKA ({ltf_dir}/{htf_dir})"

    MARKET_SCANNER_CACHE[coin_key] = {
        "symbol": symbol,
        "price": round(live_tick_price or latest_diag["close_price"], 5),
        "ltf_macd": f"{ltf_dir} ({latest_diag['ltf_hist']:+.5f})",
        "htf_macd": f"{htf_dir} ({htf_str}: {latest_diag['htf_hist']:+.5f})",
        "rsi": round(latest_diag["rsi"], 1),
        "ai_prob": round(prob_up, 1),
        "oos_precision": round(oos_prec, 1),
        "samples": samples_cnt,
        "signal": sig_label,
        "is_buy": final_buy,
    }

    return {
        "buy": final_buy,
        "sell": mtf_sell,
        "ai_prob": round(prob_up, 1),
        "oos_precision": round(oos_prec, 1),
        "atr_val": latest_diag["atr_val"],
        "ltf_dir": ltf_dir,
        "htf_dir": htf_dir,
    }


# =========================================================
# EXEKUCIA OBCHODOV & RIADENIE POZICII
# =========================================================

async def execute_buy(symbol: str, atr_val: float, ai_prob: float, oos_prec: float):
    coin = symbol.split("-")[0].upper()
    async with trade_lock:
        max_p = int(SETTINGS.get("max_parallel", 3))
        if coin in ACTIVE_TRADES or len(ACTIVE_TRADES) >= max_p:
            return
        LAST_TRADE_TIME[coin] = time.time()

        free_cap = await fetch_account_capital("USDC")
        alloc = free_cap / max(1, max_p)
        budget = alloc * 0.98 if SETTINGS.get("compounding_enabled") else min(alloc * 0.98, safe_float(SETTINGS.get("max_budget_cap"), 1000.0))
        if budget < 5.0:
            log_event(f"Nedostatok kapitalu ({free_cap:.2f} {ACTIVE_BALANCE_CCY}) pre {symbol}.")
            return

        t_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
        if t_res.get("code") != "0" or not t_res.get("data"):
            return
        ref_p = safe_float(t_res["data"][0]["last"])
        if ref_p <= 0:
            return

        lot_sz, min_sz = await asyncio.to_thread(get_instrument_rules_sync, symbol)
        sz_str = format_amount(budget / ref_p, lot_sz, min_sz)
        if not sz_str:
            return

        ord_res = await okx_request("POST", "/api/v5/trade/order", json.dumps({
            "instId": symbol, "tdMode": "cash", "side": "buy", "ordType": "market", "sz": sz_str
        }))
        if ord_res.get("code") != "0":
            DEMO_REJECTED_COOLDOWN[symbol] = time.time() + 1800.0
            log_event(f"OKX odmietlo nakup {symbol}: {ord_res.get('msg')}")
            return

        ord_id = str(ord_res.get("data", [{}])[0].get("ordId", ""))
        fill_p, fill_sz, entry_fee = await fetch_order_fill_details(symbol, ord_id, ref_p, float(sz_str))
        invested = fill_p * fill_sz

        sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.80)
        atr_mult = safe_float(SETTINGS.get("atr_sl_mult"), 1.8)
        fixed_sl = fill_p * (1.0 - sl_pct / 100.0)
        atr_sl = (fill_p - atr_val * atr_mult) if atr_val > 0 else fixed_sl
        stop_price = max(fixed_sl, atr_sl)

        ACTIVE_TRADES[coin] = {
            "symbol": symbol,
            "entry_price": fill_p,
            "current_price": fill_p,
            "highest_price": fill_p,
            "amount": fill_sz,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "invested_usdc": invested,
            "entry_fee": entry_fee,
            "stop_price": stop_price,
            "be_active": False,
            "ttp_active": False,
            "opened_ts": time.time(),
            "bought_at": get_sk_time_str(),
            "tf": CURRENT_TIMEFRAME,
            "ai_prob": ai_prob,
            "oos_precision": oos_prec,
            "live_pnl_pct": 0.0,
            "live_pnl_usdc": 0.0,
        }
        save_persistent_data()
        msg = f"NAKUP [MTF MACD + ML {ai_prob:.1f}% | OOS {oos_prec:.0f}%]: {symbol} @ {fill_p:.4f} | Investicia: {invested:.2f} {ACTIVE_BALANCE_CCY}"
        log_event(msg, persist=True)
        send_telegram_msg(f"🟢 <b>{msg}</b>")


async def close_position(coin: str, reason: str):
    coin = coin.upper()
    async with trade_lock:
        if coin not in ACTIVE_TRADES:
            return
        tr = ACTIVE_TRADES[coin]
        symbol = tr["symbol"]
        lot_sz = safe_float(tr.get("lot_sz"), 0.01)
        min_sz = safe_float(tr.get("min_sz"), 0.01)
        sell_sz = safe_float(tr.get("amount"), 0.0)

        bal_res = await okx_request("GET", f"/api/v5/account/balance?ccy={coin}")
        if bal_res.get("code") == "0":
            for acc in bal_res.get("data", []):
                for det in acc.get("details", []):
                    if str(det.get("ccy", "")).upper() == coin:
                        avail = safe_float(det.get("availBal"))
                        if avail < min_sz:
                            del ACTIVE_TRADES[coin]
                            save_persistent_data()
                            return
                        sell_sz = min(sell_sz, avail)

        sz_str = format_amount(sell_sz, lot_sz, min_sz)
        if not sz_str:
            del ACTIVE_TRADES[coin]
            save_persistent_data()
            return

        sell_res = await okx_request("POST", "/api/v5/trade/order", json.dumps({
            "instId": symbol, "tdMode": "cash", "side": "sell", "ordType": "market", "sz": sz_str
        }))
        if sell_res.get("code") != "0":
            log_event(f"Chyba predaja {symbol}: {sell_res.get('msg')}")
            return

        ord_id = str(sell_res.get("data", [{}])[0].get("ordId", ""))
        exit_p, sold_sz, exit_fee = await fetch_order_fill_details(symbol, ord_id, tr["current_price"], float(sz_str))

        entry_p = safe_float(tr["entry_price"], exit_p)
        invested = safe_float(tr["invested_usdc"], entry_p * sold_sz)
        fee_rate = safe_float(SETTINGS.get("taker_fee_pct"), 0.05) / 100.0
        total_fee = (tr.get("entry_fee", 0.0) + exit_fee) if (tr.get("entry_fee", 0.0) + exit_fee) > 0 else (invested + exit_p * sold_sz) * fee_rate
        net_usdc = (exit_p - entry_p) * sold_sz - total_fee
        net_pct = (net_usdc / invested * 100.0) if invested > 0 else 0.0

        CLOSED_TRADES_HISTORY.insert(0, {
            "time": get_sk_time_str(),
            "symbol": symbol,
            "tf": tr.get("tf", CURRENT_TIMEFRAME),
            "ai_prob": tr.get("ai_prob", 0.0),
            "pnl_pct": round(net_pct, 2),
            "pnl_usdc": round(net_usdc, 2),
            "reason": reason,
        })
        if len(CLOSED_TRADES_HISTORY) > 150:
            del CLOSED_TRADES_HISTORY[150:]

        del ACTIVE_TRADES[coin]
        LAST_TRADE_TIME[coin] = time.time()
        save_persistent_data()
        badge = "🟩" if net_usdc >= 0 else "🟥"
        msg = f"{badge} PREDAJ {symbol} ({reason}) | {entry_p:.4f} -> {exit_p:.4f} | Cisty PnL: {net_pct:+.2f}% ({net_usdc:+.2f} $)"
        log_event(msg, persist=True)
        send_telegram_msg(f"<b>{msg}</b>")


# =========================================================
# HLAVNE ASYNCHRONNE SLUCKY
# =========================================================

async def monitor_positions_loop():
    global CURRENT_STAGE
    await asyncio.sleep(2)
    while True:
        if not ACTIVE_TRADES:
            CURRENT_STAGE = f"STAV: {'AKTIVNY' if IS_BOT_ACTIVE else 'POZASTAVENY'} | TF: {CURRENT_TIMEFRAME} -> {MTF_HIGHER_MAP.get(CURRENT_TIMEFRAME, '4H')} | Cakam na MTF MACD + ML signal..."
            await asyncio.sleep(2.5)
            continue

        tp_pct = safe_float(SETTINGS.get("tp_pct"), 2.20)
        ttp_trail = safe_float(SETTINGS.get("ttp_trail_pct"), 0.65)
        be_trig = safe_float(SETTINGS.get("be_trigger_pct"), 0.90)
        fee_buf = safe_float(SETTINGS.get("taker_fee_pct"), 0.05) * 3.0
        whipsaw_sec = safe_float(SETTINGS.get("anti_whipsaw_sec"), 600.0)

        for coin in list(ACTIVE_TRADES.keys()):
            tr = ACTIVE_TRADES.get(coin)
            if not tr:
                continue
            symbol = tr["symbol"]
            t_res = await okx_public_request(f"/api/v5/market/ticker?instId={symbol}")
            cur_p = safe_float(t_res.get("data", [{}])[0].get("last")) if t_res.get("code") == "0" else tr["current_price"]
            if cur_p <= 0:
                continue

            tr["current_price"] = cur_p
            entry_p = tr["entry_price"]
            hi_p = max(tr["highest_price"], cur_p)
            tr["highest_price"] = hi_p

            gross_pct = (cur_p - entry_p) / entry_p * 100.0
            peak_pct = (hi_p - entry_p) / entry_p * 100.0
            invested = tr["invested_usdc"]
            net_usdc = invested * (gross_pct / 100.0) - (invested * fee_buf / 100.0)
            tr["live_pnl_pct"] = round(net_usdc / invested * 100.0, 2)
            tr["live_pnl_usdc"] = round(net_usdc, 2)

            be_floor = entry_p * (1.0 + fee_buf / 100.0)
            if not tr["be_active"] and peak_pct >= be_trig:
                tr["be_active"] = True
                tr["stop_price"] = max(tr["stop_price"], be_floor)
                log_event(f"Break-Even aktivovany pre {symbol} @ {tr['stop_price']:.4f}")

            if not tr["ttp_active"] and peak_pct >= tp_pct:
                tr["ttp_active"] = True
                log_event(f"Trailing TP aktivovany pre {symbol} (max +{peak_pct:.2f}%)")

            if tr["ttp_active"]:
                ttp_stop = max(hi_p * (1.0 - ttp_trail / 100.0), be_floor)
                tr["stop_price"] = max(tr["stop_price"], ttp_stop)
                if cur_p <= tr["stop_price"]:
                    await close_position(coin, f"Trailing TP (-{ttp_trail:.2f}% z maxima)")
                    continue

            if cur_p <= tr["stop_price"]:
                rsn = "Break-Even Exit" if tr["be_active"] else "Stop-Loss (ATR / Fixed)"
                await close_position(coin, rsn)
                continue

            if (time.time() - tr["opened_ts"]) >= whipsaw_sec:
                sig_res = await asyncio.to_thread(evaluate_mtf_macd_ai_sync, symbol, CURRENT_TIMEFRAME)
                if sig_res.get("sell"):
                    await close_position(coin, "MTF MACD Bearish Exit")
                    continue

        if ACTIVE_TRADES:
            lk = next(reversed(ACTIVE_TRADES))
            lt = ACTIVE_TRADES[lk]
            CURRENT_STAGE = f"STAV: Otvorene pozicie {len(ACTIVE_TRADES)}/{SETTINGS['max_parallel']} | {lt['symbol']} ({lt['live_pnl_pct']:+.2f}%)"
        await asyncio.sleep(1.5)


async def scanner_loop():
    await asyncio.sleep(2)
    log_event(f"Spusteny MTF MACD + HistGradientBoosting ML skener ({CURRENT_TIMEFRAME} + {MTF_HIGHER_MAP.get(CURRENT_TIMEFRAME, '4H')}).")
    while True:
        try:
            max_p = int(SETTINGS.get("max_parallel", 3))
            cooldown = safe_float(SETTINGS.get("reentry_cooldown_sec"), 300.0)

            for symbol in list(TOP_LIQUID_SYMBOLS):
                coin = symbol.split("-")[0].upper()
                res = await asyncio.to_thread(evaluate_mtf_macd_ai_sync, symbol, CURRENT_TIMEFRAME)

                if (
                    IS_BOT_ACTIVE
                    and res.get("buy")
                    and coin not in ACTIVE_TRADES
                    and len(ACTIVE_TRADES) < max_p
                    and time.time() >= DEMO_REJECTED_COOLDOWN.get(symbol, 0.0)
                    and (time.time() - LAST_TRADE_TIME.get(coin, 0.0)) >= cooldown
                ):
                    await execute_buy(
                        symbol=symbol,
                        atr_val=safe_float(res.get("atr_val"), 0.0),
                        ai_prob=safe_float(res.get("ai_prob"), 0.0),
                        oos_prec=safe_float(res.get("oos_precision"), 0.0),
                    )
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v skeneri: {e}")
        await asyncio.sleep(15)


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_persistent_data()
    t1 = asyncio.create_task(monitor_positions_loop())
    t2 = asyncio.create_task(scanner_loop())
    try:
        yield
    finally:
        save_persistent_data()
        t1.cancel()
        t2.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


# =========================================================
# API ENDPOINTY & WEB DASHBOARD
# =========================================================

@app.post("/api/toggle-bot")
async def api_toggle_bot():
    global IS_BOT_ACTIVE
    IS_BOT_ACTIVE = not IS_BOT_ACTIVE
    log_event(f"Bot prepnuty: {'ACTIVE' if IS_BOT_ACTIVE else 'PAUSED'}", persist=True)
    return JSONResponse({"status": "success", "is_bot_active": IS_BOT_ACTIVE})


@app.post("/api/set-tf/{tf}")
async def api_set_tf(tf: str):
    global CURRENT_TIMEFRAME
    if tf in MTF_HIGHER_MAP:
        CURRENT_TIMEFRAME = tf
        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event(f"Zmena TF na {tf} (potvrdzovaci HTF: {MTF_HIGHER_MAP[tf]})", persist=True)
        return JSONResponse({"status": "success", "tf": tf})
    return JSONResponse({"status": "error", "message": "Nepodporovany TF"})


@app.post("/api/retrain-all")
async def api_retrain_all():
    ML_MODELS_CACHE.clear()
    log_event("Vynutene pretrenovanie ML modelov na cerstvych OKX datach...", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/sell-all")
async def api_sell_all():
    for coin in list(ACTIVE_TRADES.keys()):
        await close_position(coin, "Manualny Emergency Predaj")
    return JSONResponse({"status": "success"})


@app.post("/api/sell/{coin}")
async def api_sell_one(coin: str):
    await close_position(coin.upper(), "Manualny Predaj")
    return JSONResponse({"status": "success"})


@app.post("/api/settings")
async def api_update_settings(request: Request):
    p = await request.json()
    for k in ["max_parallel", "macd_fast", "macd_slow", "macd_signal", "ai_horizon_bars"]:
        if k in p:
            SETTINGS[k] = int(p[k])
    for k in ["max_budget_cap", "ai_min_prob", "ai_target_gain_pct", "tp_pct", "ttp_trail_pct", "be_trigger_pct", "fixed_sl_pct"]:
        if k in p:
            SETTINGS[k] = float(p[k])
    ML_MODELS_CACHE.clear()
    save_persistent_data()
    log_event("Nastavenia MTF MACD + ML ulozene (modely sa pretrenuju na novych parametroch).", persist=True)
    return JSONResponse({"status": "success"})


@app.get("/api/status")
async def api_status():
    bal = await fetch_account_capital("USDC")
    wins = sum(1 for x in CLOSED_TRADES_HISTORY if safe_float(x.get("pnl_usdc")) > 0)
    tot = len(CLOSED_TRADES_HISTORY)
    net_pnl = sum(safe_float(x.get("pnl_usdc")) for x in CLOSED_TRADES_HISTORY)
    return JSONResponse({
        "is_bot_active": IS_BOT_ACTIVE,
        "timeframe": CURRENT_TIMEFRAME,
        "higher_tf": MTF_HIGHER_MAP.get(CURRENT_TIMEFRAME, "4H"),
        "stage": CURRENT_STAGE,
        "balance": bal,
        "balance_ccy": ACTIVE_BALANCE_CCY,
        "settings": SETTINGS,
        "stats": {
            "total": tot,
            "wins": wins,
            "losses": tot - wins,
            "win_rate": round((wins / tot * 100.0) if tot > 0 else 0.0, 1),
            "net_pnl": round(net_pnl, 2),
        },
        "active_trades": ACTIVE_TRADES,
        "scanner": MARKET_SCANNER_CACHE,
        "history": CLOSED_TRADES_HISTORY[:50],
        "logs": [x["line"] for x in SYSTEM_LOG_ENTRIES[:100]],
    })


HTML_UI = """<!DOCTYPE html>
<html lang="sk">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>APEX MTF MACD + Real ML (HistGradientBoosting)</title>
<style>
body { background:#060a14; color:#e2e8f0; font-family:Inter,system-ui,sans-serif; margin:0; padding:18px; }
.wrap { max-width:1380px; margin:0 auto; display:flex; flex-direction:column; gap:14px; }
.card { background:#0d1526; border:1px solid #1e293b; border-radius:10px; padding:14px 16px; }
.top { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; }
h1 { font-size:1.1rem; margin:0; color:#38bdf8; }
.sub { font-size:0.78rem; color:#94a3b8; margin-top:4px; font-family:monospace; }
.btn { background:#1e293b; color:#f8fafc; border:1px solid #334155; padding:6px 12px; border-radius:6px; cursor:pointer; font-size:0.75rem; font-weight:600; }
.btn:hover { border-color:#38bdf8; }
.btn-on { background:#065f46; border-color:#10b981; color:#ecfdf5; }
.btn-red { background:#881337; border-color:#f43f5e; color:#fff; }
.grid4 { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
.stat-lbl { font-size:0.7rem; color:#94a3b8; text-transform:uppercase; }
.stat-val { font-size:1.25rem; font-weight:700; margin-top:4px; font-family:monospace; }
table { width:100%; border-collapse:collapse; font-size:0.78rem; font-family:monospace; }
th, td { padding:8px 10px; border-bottom:1px solid #1e293b; text-align:left; }
th { color:#94a3b8; font-size:0.7rem; text-transform:uppercase; }
.green { color:#10b981; font-weight:700; }
.red { color:#f43f5e; font-weight:700; }
.cyan { color:#38bdf8; font-weight:700; }
.logs { max-height:190px; overflow-y:auto; font-family:monospace; font-size:0.75rem; color:#cbd5e1; display:flex; flex-direction:column; gap:4px; }
.cfg { display:grid; grid-template-columns:repeat(5,1fr); gap:10px; align-items:end; }
.cfg label { display:block; font-size:0.7rem; color:#94a3b8; margin-bottom:4px; }
.cfg input { width:100%; background:#060a14; border:1px solid #334155; color:#fff; padding:6px 8px; border-radius:5px; font-family:monospace; box-sizing:border-box; }
@media(max-width:900px){ .grid4, .cfg { grid-template-columns:repeat(2,1fr); } }
</style>
</head>
<body>
<div class="wrap">
  <div class="card top">
    <div>
      <h1>APEX MULTI-TF MACD + SKUTOČNÉ STROJOVÉ UČENIE (HistGradientBoosting)</h1>
      <div class="sub" id="stage">Nacitavam...</div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <button class="btn" onclick="setTf('5m')">5M→30M</button>
      <button class="btn" onclick="setTf('15m')">15M→1H</button>
      <button class="btn" onclick="setTf('30m')">30M→4H</button>
      <button class="btn" onclick="setTf('1H')">1H→4H</button>
      <button class="btn" onclick="retrainAll()">PRETRENOVAT ML</button>
      <button class="btn btn-on" id="botBtn" onclick="toggleBot()">ACTIVE</button>
      <button class="btn btn-red" onclick="sellAll()">SELL ALL</button>
    </div>
  </div>

  <div class="grid4">
    <div class="card"><div class="stat-lbl">Zostatok OKX</div><div class="stat-val cyan" id="bal">--</div></div>
    <div class="card"><div class="stat-lbl">Win Rate</div><div class="stat-val" id="wr">0.0%</div></div>
    <div class="card"><div class="stat-lbl">Obchody (W/L)</div><div class="stat-val" id="wl">0 / 0</div></div>
    <div class="card"><div class="stat-lbl">Net PnL</div><div class="stat-val" id="pnl">+0.00 $</div></div>
  </div>

  <div class="card">
    <div class="cfg">
      <div><label>Min. ML pravdepodobnost (%)</label><input id="ai_min_prob" type="number" step="1" value="{{ SETTINGS.ai_min_prob }}"></div>
      <div><label>ML Horizont (sviečky)</label><input id="ai_horizon_bars" type="number" step="1" value="{{ SETTINGS.ai_horizon_bars }}"></div>
      <div><label>Cieľový pohyb ML (%)</label><input id="ai_target_gain_pct" type="number" step="0.1" value="{{ SETTINGS.ai_target_gain_pct }}"></div>
      <div><label>Break-Even / TTP (%)</label><input id="tp_pct" type="number" step="0.1" value="{{ SETTINGS.tp_pct }}"></div>
      <div><button class="btn btn-on" style="width:100%;" onclick="saveCfg()">ULOZIT & PRETRENOVAT</button></div>
    </div>
  </div>

  <div class="card">
    <div class="stat-lbl" style="margin-bottom:8px;">Aktivne pozicie</div>
    <table>
      <thead><tr><th>Par</th><th>Vstup</th><th>Aktualna</th><th>Investicia</th><th>Net PnL</th><th>Stop / TTP</th><th>ML Odhad</th><th>Akcia</th></tr></thead>
      <tbody id="activeBody"><tr><td colspan="8">Ziadne otvorene pozicie.</td></tr></tbody>
    </table>
  </div>

  <div class="card">
    <div class="stat-lbl" style="margin-bottom:8px;">MTF MACD + ML Skener (Top 20 USDC)</div>
    <table>
      <thead><tr><th>Par</th><th>Cena</th><th>LTF MACD</th><th>HTF MACD</th><th>RSI</th><th>ML Pravdepodobnost</th><th>OOS Presnost modelu</th><th>Vzorky</th><th>Signal</th></tr></thead>
      <tbody id="scanBody"><tr><td colspan="9">Trenujem modely a skenujem trh...</td></tr></tbody>
    </table>
  </div>

  <div class="card">
    <div class="stat-lbl" style="margin-bottom:8px;">Historia obchodov</div>
    <table>
      <thead><tr><th>Cas</th><th>Par</th><th>TF</th><th>ML Odhad</th><th>Dovod</th><th>Net PnL</th></tr></thead>
      <tbody id="histBody"><tr><td colspan="6">Ziadne uzavrete obchody.</td></tr></tbody>
    </table>
  </div>

  <div class="card">
    <div class="stat-lbl" style="margin-bottom:8px;">Systemove logy</div>
    <div class="logs" id="logsBox"></div>
  </div>
</div>

<script>
async function post(url, body=null) {
  await fetch(url, { method:'POST', headers: body ? {'Content-Type':'application/json'} : {}, body: body ? JSON.stringify(body) : null });
  refresh();
}
const toggleBot = () => post('/api/toggle-bot');
const setTf = (tf) => post('/api/set-tf/' + tf);
const retrainAll = () => post('/api/retrain-all');
const sellAll = () => post('/api/sell-all');
const sellOne = (c) => post('/api/sell/' + c);
const saveCfg = () => post('/api/settings', {
  ai_min_prob: Number(document.getElementById('ai_min_prob').value),
  ai_horizon_bars: Number(document.getElementById('ai_horizon_bars').value),
  ai_target_gain_pct: Number(document.getElementById('ai_target_gain_pct').value),
  tp_pct: Number(document.getElementById('tp_pct').value),
});

async function refresh() {
  try {
    const r = await fetch('/api/status', {cache:'no-store'});
    const d = await r.json();
    document.getElementById('stage').textContent = d.stage;
    document.getElementById('bal').textContent = Number(d.balance).toFixed(2) + ' ' + d.balance_ccy;
    document.getElementById('wr').textContent = d.stats.win_rate + '%';
    document.getElementById('wl').textContent = d.stats.wins + 'W / ' + d.stats.losses + 'L';
    const pnl = Number(d.stats.net_pnl);
    const pnlEl = document.getElementById('pnl');
    pnlEl.textContent = (pnl>=0?'+':'') + pnl.toFixed(2) + ' $';
    pnlEl.className = 'stat-val ' + (pnl>=0?'green':'red');
    const b = document.getElementById('botBtn');
    b.textContent = d.is_bot_active ? 'ACTIVE' : 'PAUSED';
    b.className = 'btn ' + (d.is_bot_active ? 'btn-on' : 'btn-red');

    const aKeys = Object.entries(d.active_trades || {});
    document.getElementById('activeBody').innerHTML = aKeys.length ? aKeys.map(([c, t]) => `
      <tr>
        <td><b>${t.symbol}</b></td><td>${Number(t.entry_price).toFixed(4)}</td><td>${Number(t.current_price).toFixed(4)}</td>
        <td>${Number(t.invested_usdc).toFixed(2)} $</td>
        <td class="${t.live_pnl_usdc>=0?'green':'red'}">${t.live_pnl_pct>=0?'+':''}${t.live_pnl_pct}% (${t.live_pnl_usdc>=0?'+':''}${t.live_pnl_usdc} $)</td>
        <td>${Number(t.stop_price).toFixed(4)}</td><td class="cyan">${t.ai_prob}% (OOS ${t.oos_precision}%)</td>
        <td><button class="btn btn-red" onclick="sellOne('${c}')">SELL</button></td>
      </tr>`).join('') : '<tr><td colspan="8">Ziadne otvorene pozicie.</td></tr>';

    const sKeys = Object.values(d.scanner || {});
    document.getElementById('scanBody').innerHTML = sKeys.length ? sKeys.map(s => `
      <tr>
        <td><b>${s.symbol}</b></td><td>${s.price}</td><td>${s.ltf_macd}</td><td>${s.htf_macd}</td><td>${s.rsi}</td>
        <td class="cyan">${s.ai_prob}%</td><td>${s.oos_precision}%</td><td>${s.samples}</td>
        <td class="${s.is_buy?'green':''}">${s.signal}</td>
      </tr>`).join('') : '<tr><td colspan="9">Trenujem modely a skenujem trh...</td></tr>';

    const hList = d.history || [];
    document.getElementById('histBody').innerHTML = hList.length ? hList.map(h => `
      <tr>
        <td>${h.time}</td><td><b>${h.symbol}</b></td><td>${h.tf}</td><td class="cyan">${h.ai_prob}%</td><td>${h.reason}</td>
        <td class="${h.pnl_usdc>=0?'green':'red'}">${h.pnl_pct>=0?'+':''}${h.pnl_pct}% (${h.pnl_usdc>=0?'+':''}${h.pnl_usdc} $)</td>
      </tr>`).join('') : '<tr><td colspan="6">Ziadne uzavrete obchody.</td></tr>';

    document.getElementById('logsBox').innerHTML = (d.logs || []).map(l => `<div>${l}</div>`).join('');
  } catch(e) {}
}
refresh();
setInterval(refresh, 2500);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(Template(HTML_UI).render(SETTINGS=SETTINGS))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
