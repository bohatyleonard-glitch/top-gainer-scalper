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
from fastapi.responses import HTMLResponse, JSONResponse, Response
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

# --- OKX KLUCE & BEZPECNOST ---
OKX_API_KEY = os.getenv("OKX_API_KEY", "54ebe9fe-1fd0-443d-8f76-0cd1a3439ddb").strip()
OKX_SECRET = os.getenv("OKX_SECRET", "FBD5C8332D88E3ED5662470CA9C3E813").strip()
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "Novyzeland111/").strip()

# --- TELEGRAM NOTIFIKACIE & INTERAKTIVNY BOT ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "9227883965:AAE__b-pnlQFeLMs2tz8NT2alUTxD5fal8U").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "9130979784").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

# Sukromne poziadavky (zostatok, nakup, predaj) -> OKX Demo EEA
_env_demo_url = os.getenv("OKX_DEMO_BASE_URL", os.getenv("OKX_BASE_URL", "https://eea.okx.com")).strip().rstrip("/")
OKX_DEMO_BASE_URL = "https://eea.okx.com" if (not _env_demo_url or "www.okx.com" in _env_demo_url) else _env_demo_url
# Verejne trhove data (grafy/sviecky, tickery, instrumenty) -> OKX Live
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
STATE_FILE = os.getenv("BOT_STATE_FILE", "").strip() or os.path.join(DATA_DIR, "apex_bjorgum_sar_state.json")
SHADOW_TRADES_FILE = os.getenv("SHADOW_TRADES_FILE", "").strip() or os.path.join(DATA_DIR, "shadow_sar_trades.json")
AI_MEMORY_FILE = os.getenv("AI_MEMORY_FILE", "").strip() or os.path.join(DATA_DIR, "ai_trade_memory.json")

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

# --- GLOBALNY STAV BOTA (PREDVOLENY 30M NATIVNY TF) ---
IS_BOT_ACTIVE = True
CURRENT_TIMEFRAME = "30M"
CURRENT_STAGE = "STAV: Cisty start bota (30M Nativny OKX · Real Fill Price · BE +0.5% · TTP +1.3%/-0.35% · SL -1.5%)..."
MARKET_REGIME = "BULL"
IS_SIDEWAYS_MARKET = False
REGIME_CONFIRM_STREAK = 0
PENDING_MARKET_REGIME = "BULL"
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

SHADOW_OPEN_TRADES: dict[str, dict] = {}
SHADOW_CLOSED_TRADES: list[dict] = []

# --- AI PAMAT & PORADCA ---
AI_MEMORY_DATA: dict = {
    "observations": [],
    "coin_stats": {},
    "tg_recommendations": {},
    "tg_eval_history": [],
}
LAST_AI_TG_ALERT_TS: dict[str, float] = {}
AI_LIVE_ADVICE_TOP3: list[dict] = []

SYSTEM_LOG_ENTRIES: list[dict] = []
SYSTEM_LOG_24H_ENTRIES: list[dict] = []
SYSTEM_LOGS: list[str] = []
trade_lock = asyncio.Lock()

# --- 30M NATIVNY TF PRESET + 2-STUPNOVA OCHRANA (SKORY BE +0.5% -> TTP +1.3% / -0.35% -> SL -1.5%) ---
TF_DEFAULT_PRESET = {
    "sar_start": 0.043,
    "sar_inc": 0.043,
    "sar_max": 0.340,
    "exit_mode": "SAR_RED_DOT",       # Predaj na uzavretej cervenej SAR bodke
    "t3_len": 8,
    "t3_vfactor": 0.7,
    "only_confirmed": True,             # Vyhodnocovat uzavrete sviecky (ziadne falosne knoty pocas sviecky)
    "early_entry_enabled": False,       # Vstupovat az po potvrdenom obrate SAR (vyssi Win Rate)
    "early_entry_dist_pct": 0.15,
    "anti_whipsaw_sec": 600,            # Ochrana 10 minut (1/3 z 30m sviecky) proti predcasnemu SAR vystupu
    "strict_buy_sell_cycle": True,      # Prisny cyklus BUY -> SELL -> BUY
    "use_atr_risk": False,
    "atr_len": 14,
    "atr_sl_mult": 1.5,
    "tp_pct": 1.30,                     # Aktivacia Trailing TP pri +1.30%
    "use_ttp": True,
    "ttp_trail_pct": 0.35,              # Trailing TP odstup 0.35% z maxima (uzamkne min. +0.95%)
    "use_fixed_sl": True,
    "fixed_sl_pct": 1.50,               # Havarijny Stop-Loss 1.50%
    "use_trailing": False,              # Vypnute, aby nekonkurovalo TTP a BE
    "trail_pct": 1.50,
    "use_breakeven": True,              # 1. stupen ochrany: Skory Break-Even
    "be_trigger_pct": 0.50,             # Pri zisku +0.50% posunie ochranu na vstupnu cenu + poplatky
    "simulate_fees": True,
    "taker_fee_pct": 0.05,
    "ai_observe_only": True,
    "ai_tg_notify": True,
    "ai_tg_min_prob": 62.0,
}

SETTINGS = {
    "max_parallel": 4,
    "max_budget_cap": 1000.0,
    "compounding_enabled": False,
    "use_btc_filter": False,
    "block_bear_sideways_buys": True,
    "reentry_cooldown_sec": 60,
    "shadow_sim_enabled": True,
    **TF_DEFAULT_PRESET,
}


def apply_default_preset_settings(force_overwrite: bool = False):
    """Aplikuje predvolene hodnoty pre 30M TF."""
    for k, v in TF_DEFAULT_PRESET.items():
        if force_overwrite or k not in SETTINGS:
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
    elif any(k in upper for k in ["NAKUP", "UZAVRETA POZICIA", "PREDAJ", "BUY", "SELL", "SHADOW", "TTP", "T3", "AI PORADCA", "FILL", "BREAK-EVEN"]):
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


# =========================================================
# AI PAMAT, UCENIE A TELEGRAM PORADCA (OBSERVE ONLY)
# =========================================================

def save_ai_memory():
    try:
        _ensure_parent_dir(AI_MEMORY_FILE)
        tmp_path = f"{AI_MEMORY_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(AI_MEMORY_DATA, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, AI_MEMORY_FILE)
    except Exception:
        pass


def load_ai_memory():
    global AI_MEMORY_DATA
    try:
        if not os.path.exists(AI_MEMORY_FILE):
            return
        with open(AI_MEMORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            AI_MEMORY_DATA["observations"] = data.get("observations", [])[:1000]
            AI_MEMORY_DATA["coin_stats"] = data.get("coin_stats", {})
            AI_MEMORY_DATA["tg_recommendations"] = data.get("tg_recommendations", {})
            AI_MEMORY_DATA["tg_eval_history"] = data.get("tg_eval_history", [])[:200]
    except Exception:
        pass


def compute_ai_trade_probability(
    coin: str,
    sar_dist_pct: float,
    t3_slope_pct: float,
    is_early_entry: bool,
    atr_pct: float,
) -> tuple[float, str]:
    coin_u = coin.upper()
    c_stat = AI_MEMORY_DATA.get("coin_stats", {}).get(coin_u, {})
    c_total = int(c_stat.get("total", 0))
    c_wins = int(c_stat.get("wins", 0))

    score = 54.0
    reasons = []

    if t3_slope_pct > 0.08:
        score += 11.0
        reasons.append("silny rast T3")
    elif t3_slope_pct > 0.02:
        score += 6.0
        reasons.append("modra T3 rastie")

    if is_early_entry:
        score += 4.0
        reasons.append("skorsi vstup pred SAR")
    elif 0.0 <= sar_dist_pct <= 0.65:
        score += 8.0
        reasons.append("cerstvy potvrdeny obrat SAR")
    elif sar_dist_pct > 1.5:
        score -= 8.0
        reasons.append("neskorsi vstup")

    if 0.30 <= atr_pct <= 2.8:
        score += 4.0
        reasons.append("optimalna volatilita")

    if c_total >= 2:
        hist_wr = (c_wins / c_total) * 100.0
        weight = min(0.45, c_total * 0.06)
        score = score * (1.0 - weight) + hist_wr * weight
        reasons.append(f"AI historia coinu {hist_wr:.0f}% ({c_wins}/{c_total})")
    else:
        reasons.append("AI zbiera prve vzorky")

    final_prob = round(max(15.0, min(96.0, score)), 1)
    return final_prob, " · ".join(reasons)


def record_ai_learning_outcome(
    symbol: str,
    tf: str,
    entry_price: float,
    exit_price: float,
    pnl_pct: float,
    pnl_usdc: float,
    reason: str,
    entry_context: dict | None = None,
    source_type: str = "REAL",
):
    coin_u = symbol.split("-")[0].upper()
    is_win = pnl_usdc > 0
    ctx = entry_context or {}

    obs = {
        "time": get_sk_time_str(),
        "symbol": symbol,
        "coin": coin_u,
        "tf": tf,
        "source": source_type,
        "win": is_win,
        "pnl_pct": round(pnl_pct, 2),
        "pnl_usdc": round(pnl_usdc, 2),
        "sar_dist_pct": round(safe_float(ctx.get("sar_dist_pct"), 0.0), 3),
        "t3_slope_pct": round(safe_float(ctx.get("t3_slope_pct"), 0.0), 4),
        "is_early": bool(ctx.get("is_early_entry", False)),
        "ai_prob_at_entry": round(safe_float(ctx.get("ai_prob"), 55.0), 1),
        "reason": reason,
    }
    AI_MEMORY_DATA.setdefault("observations", []).insert(0, obs)
    if len(AI_MEMORY_DATA["observations"]) > 1000:
        del AI_MEMORY_DATA["observations"][1000:]

    c_stats = AI_MEMORY_DATA.setdefault("coin_stats", {}).setdefault(coin_u, {
        "total": 0, "wins": 0, "losses": 0, "net_pnl_usdc": 0.0, "avg_pnl_pct": 0.0
    })
    prev_tot = int(c_stats["total"])
    new_tot = prev_tot + 1
    c_stats["total"] = new_tot
    if is_win:
        c_stats["wins"] = int(c_stats["wins"]) + 1
    else:
        c_stats["losses"] = int(c_stats["losses"]) + 1
    c_stats["net_pnl_usdc"] = round(safe_float(c_stats["net_pnl_usdc"]) + pnl_usdc, 2)
    c_stats["avg_pnl_pct"] = round(((safe_float(c_stats["avg_pnl_pct"]) * prev_tot) + pnl_pct) / new_tot, 2)

    tg_recs = AI_MEMORY_DATA.setdefault("tg_recommendations", {})
    if coin_u in tg_recs:
        rec = tg_recs.pop(coin_u)
        pred_prob = safe_float(rec.get("prob"), 65.0)
        had_truth = is_win
        verdict_icon = "✅" if had_truth else "❌"
        verdict_txt = "AI MALA PRAVDU (ZISK)" if had_truth else "AI SA MYLILA (STRATA)"

        eval_item = {
            "time": get_sk_time_str(),
            "symbol": symbol,
            "tf": tf,
            "predicted_prob": pred_prob,
            "actual_win": had_truth,
            "pnl_pct": round(pnl_pct, 2),
            "pnl_usdc": round(pnl_usdc, 2),
            "verdict": verdict_txt,
        }
        AI_MEMORY_DATA.setdefault("tg_eval_history", []).insert(0, eval_item)
        if len(AI_MEMORY_DATA["tg_eval_history"]) > 200:
            del AI_MEMORY_DATA["tg_eval_history"][200:]

        if bool(SETTINGS.get("ai_tg_notify", True)):
            eval_stats = get_ai_memory_summary()
            send_telegram_msg(
                f"{verdict_icon} <b>AI VYHODNOTENIE OBCHODU</b>\n"
                f"<b>Token:</b> {symbol} ({tf})\n"
                f"<b>Pôvodný odhad AI:</b> {pred_prob:.1f}% šanca na zisk\n"
                f"<b>Výsledok:</b> {verdict_txt}\n"
                f"<b>Čistý PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)\n"
                f"<b>Celková presnosť AI odporúčaní:</b> {eval_stats['tg_accuracy_pct']:.1f}% ({eval_stats['tg_hits']}/{eval_stats['tg_total']})"
            )

    save_ai_memory()


def maybe_send_ai_telegram_advice(symbol: str, tf: str, price: float, ai_prob: float, reason_txt: str):
    if not bool(SETTINGS.get("ai_tg_notify", True)):
        return
    min_prob = safe_float(SETTINGS.get("ai_tg_min_prob"), 62.0)
    if ai_prob < min_prob:
        return

    coin_u = symbol.split("-")[0].upper()
    now_ts = time.time()
    if now_ts - LAST_AI_TG_ALERT_TS.get(coin_u, 0.0) < 1800.0:
        return

    tg_recs = AI_MEMORY_DATA.setdefault("tg_recommendations", {})
    if coin_u in tg_recs:
        return

    LAST_AI_TG_ALERT_TS[coin_u] = now_ts
    tg_recs[coin_u] = {
        "symbol": symbol,
        "tf": tf,
        "entry_price": price,
        "prob": ai_prob,
        "sent_at": get_sk_time_str(),
        "reason": reason_txt,
    }
    save_ai_memory()

    log_event(f"AI PORADCA [Telegram]: Odporucam {symbol} ({tf}) · Pravdepodobnost uspechu: {ai_prob:.1f}% ({reason_txt})")
    send_telegram_msg(
        f"🤖 <b>AI PORADCA: ODPORÚČAM NÁKUP</b>\n"
        f"<b>Token z Top 20:</b> {symbol} (TF: {tf})\n"
        f"<b>Aktuálna cena:</b> {price:.4f} USDC\n"
        f"<b>Pravdepodobnosť úspechu:</b> <b>{ai_prob:.1f}%</b>\n"
        f"<b>Dôvod AI:</b> {reason_txt}\n"
        f"<i>Po uzavretí obchodu pošlem vyhodnotenie, či mala AI pravdu.</i>"
    )


def get_ai_memory_summary() -> dict:
    obs = AI_MEMORY_DATA.get("observations", [])
    total = len(obs)
    wins = sum(1 for x in obs if x.get("win"))
    wr = (wins / total * 100.0) if total > 0 else 0.0

    evals = AI_MEMORY_DATA.get("tg_eval_history", [])
    tg_total = len(evals)
    tg_hits = sum(1 for x in evals if x.get("actual_win"))
    tg_acc = (tg_hits / tg_total * 100.0) if tg_total > 0 else 0.0

    return {
        "mode": "OBSERVE_ONLY" if SETTINGS.get("ai_observe_only", True) else "ACTIVE_FILTER",
        "total_learned": total,
        "wins": wins,
        "losses": total - wins,
        "win_rate": round(wr, 1),
        "tg_total": tg_total,
        "tg_hits": tg_hits,
        "tg_accuracy_pct": round(tg_acc, 1),
        "top3_advice": AI_LIVE_ADVICE_TOP3[:3],
        "recent_evals": evals[:15],
    }


def calculate_shadow_stats() -> dict:
    total = len(SHADOW_CLOSED_TRADES)
    wins = sum(1 for t in SHADOW_CLOSED_TRADES if safe_float(t.get("pnl_usdc")) > 0)
    losses = total - wins
    net_pnl = sum(safe_float(t.get("pnl_usdc")) for t in SHADOW_CLOSED_TRADES)
    win_rate = (wins / total * 100.0) if total > 0 else 0.0
    return {
        "enabled": bool(SETTINGS.get("shadow_sim_enabled", True)),
        "learn_ai": True,
        "open_count": len(SHADOW_OPEN_TRADES),
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": round(win_rate, 1),
        "net_pnl": round(net_pnl, 2),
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
        save_shadow_trades()
        save_ai_memory()
    except Exception:
        pass


def load_persistent_data():
    global CURRENT_TIMEFRAME, SETTINGS, ACTIVE_TRADES, COIN_CYCLE_STATE, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
    load_shadow_trades()
    load_ai_memory()
    try:
        if not os.path.exists(STATE_FILE):
            CURRENT_TIMEFRAME = "30M"
            apply_default_preset_settings(force_overwrite=True)
            return
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return
        saved_tf = str(payload.get("timeframe", "30M")).upper().strip()
        if saved_tf.lower() in ALLOWED_TIMEFRAMES:
            CURRENT_TIMEFRAME = saved_tf
        saved_settings = payload.get("settings")
        if isinstance(saved_settings, dict):
            for k, v in saved_settings.items():
                if k in SETTINGS:
                    SETTINGS[k] = v
            if "tp_pct" not in saved_settings and "atr_tp_mult" in saved_settings:
                SETTINGS["tp_pct"] = safe_float(saved_settings.get("atr_tp_mult"), 1.30)
        apply_default_preset_settings(force_overwrite=False)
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
            SYSTEM_LOG_24H_ENTRIES[:] = saved_log_24h[:5000]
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
    if len(SYSTEM_LOG_24H_ENTRIES) > 5000:
        del SYSTEM_LOG_24H_ENTRIES[5000:]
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


def calc_t3_fast_series(closes: list[float], length: int = 8, vfactor: float = 0.7) -> list[float]:
    """Vypocita Tillson T3 Fast seriu cez 6 kaskadovych EMA."""
    if not closes:
        return []
    a = max(0.0, min(1.0, safe_float(vfactor, 0.7)))
    c1 = -(a ** 3)
    c2 = 3.0 * (a ** 2) + 3.0 * (a ** 3)
    c3 = -6.0 * (a ** 2) - 3.0 * a - 3.0 * (a ** 3)
    c4 = 1.0 + 3.0 * a + (a ** 3) + 3.0 * (a ** 2)
    alpha = 2.0 / (max(1, int(length)) + 1.0)

    e1, e2, e3, e4, e5, e6 = [], [], [], [], [], []
    for i, c in enumerate(closes):
        if i == 0:
            e1.append(c)
            e2.append(c)
            e3.append(c)
            e4.append(c)
            e5.append(c)
            e6.append(c)
        else:
            v1 = c * alpha + e1[-1] * (1.0 - alpha)
            v2 = v1 * alpha + e2[-1] * (1.0 - alpha)
            v3 = v2 * alpha + e3[-1] * (1.0 - alpha)
            v4 = v3 * alpha + e4[-1] * (1.0 - alpha)
            v5 = v4 * alpha + e5[-1] * (1.0 - alpha)
            v6 = v5 * alpha + e6[-1] * (1.0 - alpha)
            e1.append(v1)
            e2.append(v2)
            e3.append(v3)
            e4.append(v4)
            e5.append(v5)
            e6.append(v6)

    return [c1 * e6[i] + c2 * e5[i] + c3 * e4[i] + c4 * e3[i] for i in range(len(closes))]


def evaluate_t3_fast_state(
    closes: list[float],
    length: int = 8,
    vfactor: float = 0.7,
    live_price: float | None = None,
) -> tuple[bool, bool, float, float]:
    """
    Vrati (t3_is_blue, t3_turned_red, curr_t3_val, t3_slope_pct).
    """
    series = list(closes)
    if live_price is not None and live_price > 0:
        if series:
            series[-1] = live_price
        else:
            series.append(live_price)
    if len(series) < 3:
        val = series[-1] if series else 0.0
        return True, False, val, 0.0

    t3 = calc_t3_fast_series(series, length=length, vfactor=vfactor)
    idx = len(t3) - 1
    curr_t3 = t3[idx]
    prev_t3 = t3[idx - 1]
    prev2_t3 = t3[idx - 2]

    t3_is_blue = curr_t3 >= prev_t3
    was_blue = prev_t3 >= prev2_t3
    turned_red = was_blue and (curr_t3 < prev_t3)
    slope_pct = ((curr_t3 - prev_t3) / prev_t3 * 100.0) if prev_t3 > 0 else 0.0
    return t3_is_blue, turned_red, curr_t3, slope_pct


def calc_parabolic_sar_series(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    start: float = 0.043,
    inc: float = 0.043,
    max_af: float = 0.340,
) -> tuple[list[float], list[bool]]:
    """Algoritmus Bjorgum Parabolic SAR."""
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
    "3m": ("1m", 3, 180_000),
    "8m": ("1m", 8, 480_000),
    "10m": ("5m", 2, 600_000),
    "20m": ("5m", 4, 1_200_000),
    "45m": ("15m", 3, 2_700_000),
}


def _aggregate_okx_candles(raw_candles: list, factor: int, bucket_ms: int) -> list:
    if not raw_candles or factor <= 1:
        return raw_candles
    asc = list(reversed(raw_candles))
    buckets: dict[int, list] = {}
    for c in asc:
        ts_ms = int(safe_float(c[0], 0.0))
        if ts_ms <= 0:
            continue
        b_start = (ts_ms // bucket_ms) * bucket_ms
        buckets.setdefault(b_start, []).append(c)

    grouped = []
    for b_start in sorted(buckets.keys()):
        chunk = buckets[b_start]
        if len(chunk) < factor and b_start != max(buckets.keys()):
            continue
        first_c = chunk[0]
        last_c = chunk[-1]
        o_val = safe_float(first_c[1])
        h_val = max(safe_float(c[2]) for c in chunk)
        l_val = min(safe_float(c[3]) for c in chunk)
        c_val = safe_float(last_c[4])
        v_val = sum(safe_float(c[5]) for c in chunk)
        vol_ccy_val = sum(safe_float(c[6]) if len(c) > 6 else 0.0 for c in chunk)
        vol_ccy_quote_val = sum(safe_float(c[7]) if len(c) > 7 else 0.0 for c in chunk)
        confirm_val = "1" if (len(chunk) == factor and str(last_c[8]) == "1") else "0"
        grouped.append([
            str(b_start),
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
        src_bar, factor, bucket_ms = _CUSTOM_BAR_AGGREGATION[bar_val]
        orig_limit = int(qs.get("limit", ["300"])[0] or "300")
        need_limit = min(300, max(160, orig_limit * factor + factor))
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
                agg_data = _aggregate_okx_candles(fb_res["data"], factor, bucket_ms)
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
        return {"code": "-1", "msg": "Chybaju OKX API kluce v .env", "data": []}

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


async def fetch_order_fill_details(
    inst_id: str,
    ord_id: str,
    fallback_price: float,
    fallback_size: float,
) -> tuple[float, float, float]:
    """
    Ziska skutocnu priemernu cenu vykonania (avgPx), vyplnene mnozstvo (accFillSz)
    a poplatok z detailu OKX objednavky, aby PnL presne sedel s burzou.
    """
    if not ord_id:
        return fallback_price, fallback_size, 0.0

    for attempt in range(4):
        await asyncio.sleep(0.25 if attempt == 0 else 0.45)
        q_path = f"/api/v5/trade/order?instId={urllib.parse.quote(inst_id)}&ordId={urllib.parse.quote(ord_id)}"
        detail_res = await okx_request("GET", q_path)
        if detail_res.get("code") == "0" and detail_res.get("data"):
            d = detail_res["data"][0]
            avg_px = safe_float(d.get("avgPx"), 0.0)
            fill_sz = safe_float(d.get("accFillSz"), 0.0)
            fee_raw = abs(safe_float(d.get("fee"), 0.0))
            state = str(d.get("state", "")).lower()
            if avg_px > 0 and fill_sz > 0 and state in {"filled", "partially_filled"}:
                return avg_px, fill_sz, fee_raw

    return fallback_price, fallback_size, 0.0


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


def update_shadow_trades_from_scanner():
    """Imaginarny SAR simulator krmiaci stredovu kartu a AI pamat."""
    if not SETTINGS.get("shadow_sim_enabled", True):
        return
    state_changed = False
    now_ts = time.time()
    anti_whipsaw_sec = safe_float(SETTINGS.get("anti_whipsaw_sec"), 600.0)
    fee_buffer_pct = (safe_float(SETTINGS.get("taker_fee_pct"), 0.05) * 2.2) if SETTINGS.get("simulate_fees", True) else 0.02

    for coin_key, sc in list(MARKET_SCANNER_CACHE.items()):
        cur_p = safe_float(sc.get("price"), 0.0)
        sym = str(sc.get("symbol") or f"{coin_key}-USDC")
        if cur_p <= 0:
            continue
        if coin_key in SHADOW_OPEN_TRADES:
            st = SHADOW_OPEN_TRADES[coin_key]
            ent_p = safe_float(st.get("entry_price"), cur_p)
            hi_p = max(safe_float(st.get("highest_price"), ent_p), cur_p)
            st["current_price"] = cur_p
            st["highest_price"] = hi_p
            gross_pct = ((cur_p - ent_p) / ent_p * 100.0) if ent_p > 0 else 0.0
            inv = safe_float(st.get("notional_usdc"), 100.0)
            gross_u = inv * (gross_pct / 100.0)
            _, _, fee_u = calc_simulated_fee_metrics(inv, max(0.0, inv + gross_u))
            net_u = gross_u - fee_u
            net_pct = (net_u / inv * 100.0) if inv > 0 else 0.0

            tp_pct_val = safe_float(SETTINGS.get("tp_pct"), 1.30)
            ttp_trail = safe_float(SETTINGS.get("ttp_trail_pct"), 0.35)
            fixed_sl = safe_float(SETTINGS.get("fixed_sl_pct"), 1.50)
            be_trig = safe_float(SETTINGS.get("be_trigger_pct"), 0.50)
            use_be = bool(SETTINGS.get("use_breakeven", True))

            if (((hi_p - ent_p) / ent_p * 100.0) if ent_p > 0 else 0.0) >= tp_pct_val:
                st["ttp_active"] = True
            if use_be and (((hi_p - ent_p) / ent_p * 100.0) if ent_p > 0 else 0.0) >= be_trig:
                st["be_active"] = True

            age_sec = now_ts - safe_float(st.get("opened_ts"), 0.0)
            can_sar_exit = age_sec >= anti_whipsaw_sec
            be_floor_p = ent_p * (1.0 + (fee_buffer_pct / 100.0))

            exit_reason = None
            if st.get("ttp_active", False):
                ttp_stop = max(hi_p * (1.0 - ttp_trail / 100.0), be_floor_p)
                if cur_p <= ttp_stop:
                    exit_reason = f"Shadow TTP (-{ttp_trail:.2f}%)"
            if exit_reason is None and use_be and st.get("be_active", False) and cur_p <= be_floor_p:
                exit_reason = "Shadow Break-Even (na nule + poplatky)"
            if exit_reason is None and gross_pct <= -fixed_sl:
                exit_reason = f"Shadow Havarijny SL (-{fixed_sl:.2f}%)"
            if exit_reason is None and can_sar_exit and str(sc.get("signal", "")) == "SELL":
                exit_reason = "Shadow Exit (Potvrdena cervena SAR bodka)"

            if exit_reason:
                SHADOW_CLOSED_TRADES.insert(0, {
                    "time": get_sk_time_str(),
                    "symbol": sym,
                    "tf": CURRENT_TIMEFRAME,
                    "mode": str(SETTINGS.get("exit_mode", "SAR_RED_DOT")),
                    "entry_price": round(ent_p, 6),
                    "exit_price": round(cur_p, 6),
                    "pnl_pct": round(net_pct, 2),
                    "pnl_usdc": round(net_u, 2),
                    "reason": exit_reason,
                })
                if len(SHADOW_CLOSED_TRADES) > 300:
                    del SHADOW_CLOSED_TRADES[300:]

                record_ai_learning_outcome(
                    symbol=sym,
                    tf=CURRENT_TIMEFRAME,
                    entry_price=ent_p,
                    exit_price=cur_p,
                    pnl_pct=net_pct,
                    pnl_usdc=net_u,
                    reason=exit_reason,
                    entry_context=st.get("ai_ctx", {}),
                    source_type="SHADOW",
                )

                del SHADOW_OPEN_TRADES[coin_key]
                state_changed = True
        else:
            if str(sc.get("signal", "")) == "BUY" and len(SHADOW_OPEN_TRADES) < int(SETTINGS.get("max_parallel", 4)):
                SHADOW_OPEN_TRADES[coin_key] = {
                    "symbol": sym,
                    "tf": CURRENT_TIMEFRAME,
                    "mode": str(SETTINGS.get("exit_mode", "SAR_RED_DOT")),
                    "entry_price": cur_p,
                    "current_price": cur_p,
                    "highest_price": cur_p,
                    "notional_usdc": 100.0,
                    "ttp_active": False,
                    "be_active": False,
                    "opened_at": get_sk_time_str(),
                    "opened_ts": now_ts,
                    "ai_ctx": sc.get("ai_ctx", {}),
                }
                state_changed = True
    if state_changed:
        save_shadow_trades()


def scan_top_gainers_ai_sync(bar_tf: str = "30m") -> dict:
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
        strict_cycle = bool(SETTINGS.get("strict_buy_sell_cycle", True))
        t3_len = max(1, int(SETTINGS.get("t3_len", 8)))
        t3_vf = safe_float(SETTINGS.get("t3_vfactor"), 0.7)
        early_enabled = bool(SETTINGS.get("early_entry_enabled", False))
        early_dist = safe_float(SETTINGS.get("early_entry_dist_pct"), 0.15)
        only_confirmed = bool(SETTINGS.get("only_confirmed", True))

        for chg_pct, vol_24h, last_p, inst in top_candidates:
            coin_k = inst.split("-")[0].upper()
            c_res = okx_public_request_sync(f"/api/v5/market/candles?instId={inst}&bar={bar_tf}&limit=200")
            sar_val = 0.0
            atr_val = 0.0
            sar_state_lbl = "SAR NEUTRAL"
            status_color = "muted"
            exec_sig = "CAKAJ"
            ai_score = 40.0
            risk_note = "SAR + T3 Fast skener"
            can_buy_candidate = False

            if c_res.get("code") == "0" and c_res.get("data") and len(c_res["data"]) >= 10:
                candles = list(reversed(c_res["data"]))
                use_candles = candles[:-1] if (only_confirmed and len(candles) >= 3) else candles
                h_s = [safe_float(c[2]) for c in use_candles]
                l_s = [safe_float(c[3]) for c in use_candles]
                c_s = [safe_float(c[4]) for c in use_candles]
                if not only_confirmed:
                    c_s[-1] = last_p
                    h_s[-1] = max(h_s[-1], last_p)
                    l_s[-1] = min(l_s[-1], last_p)

                sar_series, bull_series = calc_parabolic_sar_series(h_s, l_s, c_s, sar_start, sar_inc, sar_max)
                atr_series = calc_atr_series(h_s, l_s, c_s, atr_len)
                idx = len(c_s) - 1
                sar_val = sar_series[idx]
                atr_val = atr_series[idx] if atr_series else 0.0
                is_bull = bull_series[idx]
                prev_bull = bull_series[idx - 1] if idx >= 1 else is_bull
                turn_bull = is_bull and (not prev_bull)
                turn_bear = (not is_bull) and prev_bull

                t3_is_blue, _, _, t3_slope = evaluate_t3_fast_state(
                    c_s,
                    length=t3_len,
                    vfactor=t3_vf,
                    live_price=None if only_confirmed else last_p,
                )
                dist_to_sar_pct = ((sar_val - last_p) / last_p * 100.0) if (not is_bull and last_p > 0) else 99.0
                early_buy = early_enabled and (not is_bull) and t3_is_blue and (0.0 < dist_to_sar_pct <= early_dist)

                cyc_state = COIN_CYCLE_STATE.get(coin_k, "READY_BUY")
                if coin_k in ACTIVE_TRADES:
                    cyc_state = "IN_POSITION"
                elif cyc_state == "IN_POSITION":
                    cyc_state = "AWAITING_NEW_BUY"
                    COIN_CYCLE_STATE[coin_k] = "AWAITING_NEW_BUY"

                if cyc_state == "AWAITING_NEW_BUY" and (turn_bull or early_buy):
                    cyc_state = "READY_BUY"
                    COIN_CYCLE_STATE[coin_k] = "READY_BUY"

                sar_state_lbl = "MODRY SAR" if is_bull else "CERVENY SAR"
                atr_pct = (atr_val / last_p * 100.0) if last_p > 0 else 0.5
                ai_score, ai_note = compute_ai_trade_probability(
                    coin_k,
                    ((last_p - sar_val) / last_p * 100.0) if last_p > 0 else 0.0,
                    t3_slope,
                    early_buy,
                    atr_pct,
                )

                if cyc_state == "IN_POSITION":
                    if turn_bear:
                        status_color = "red"
                        exec_sig = "SELL (CERVENA SAR)"
                        risk_note = "Signal na predaj otvorenej pozicie"
                    else:
                        status_color = "cyan"
                        exec_sig = "DRZ (CAKA NA CERVENU SAR)"
                        risk_note = "Pozicia otvorena"
                elif strict_cycle and cyc_state == "AWAITING_NEW_BUY":
                    status_color = "yellow"
                    exec_sig = "CAKA NA NOVY SAR BUY"
                    risk_note = "Po predaji caka na dalsi obrat"
                elif not t3_is_blue:
                    status_color = "red"
                    exec_sig = "BLOK T3 CERVENA"
                    risk_note = "Zakaz nakupu (T3 Fast je cervena)"
                elif turn_bull or early_buy:
                    status_color = "green"
                    exec_sig = "BUY (SKORSI SAR)" if early_buy else "BUY (MODRY SAR)"
                    risk_note = ai_note
                    can_buy_candidate = True
                else:
                    status_color = "muted"
                    exec_sig = sar_state_lbl
                    risk_note = ai_note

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
        log_event(f"Chyba v Top Gainer skeneri: {e}")
        return TOP_GAINER_PICK


async def scan_top_gainers_ai(bar_tf: str = "30m") -> dict:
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


def get_market_regime_and_sideways_sync(bar_tf: str = "30m") -> tuple[str, bool]:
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
        min_crosses, max_rng_pct = (5, 1.50) if tf_clean in ("15m", "20m") else (4, 2.30)
        is_sideways = (crosses >= min_crosses) and (rng_pct < max_rng_pct)
        if is_sideways:
            return "SIDEWAYS", True
        regime = "BULL" if ema_fast[-1] >= ema_slow[-1] else "BEAR"
        return regime, False
    except Exception:
        return "BULL", False


async def get_market_regime_and_sideways(bar_tf: str = "30m") -> tuple[str, bool]:
    return await asyncio.to_thread(get_market_regime_and_sideways_sync, bar_tf)


def check_btc_health_sync() -> bool:
    if not SETTINGS.get("use_btc_filter", False):
        return True
    try:
        res = okx_public_request_sync("/api/v5/market/candles?instId=BTC-USDC&bar=30m&limit=40")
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


def evaluate_sar_long_strategy_sync(
    symbol: str,
    bar_tf: str = "30m",
    exit_only_for_active: bool = False,
    live_tick_price: float | None = None,
) -> dict:
    """
    Vyhodnoti strategiu:
    - Pri only_confirmed=True sa SAR a T3 pocitaju z uzavretych sviecok (ziadne prebliknutia knotov),
      zatial co live_tick_price sa pouziva pre zobrazenie ceny a okamzite BE / TTP / SL.
    - Prisny cyklus BUY -> SELL -> BUY.
    """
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
                "oscillator": 0.0,
                "sar_state": "--",
                "impulse": "CAKA",
                "ai_score": "--",
                "ai_prob_num": 0.0,
                "trade_status": "---",
                "be_status": "VYPNUTY",
                "ttp_status": "VYPNUTY",
                "ts_status": "VYPNUTY",
                "cycle_state": COIN_CYCLE_STATE.get(coin_key, "READY_BUY"),
                "status_color": "muted",
                "exec_signal": "DEMO BLOK (SAR SKENER)" if is_demo_cooldown else "CAKAJ",
                "signal": "CHYBA DAT",
                "demo_unsupported": is_demo_cooldown,
            }
            return {"buy": False, "sell": False, "sell_reason": "", "sar_val": 0.0, "atr_val": 0.0, "block_reason": ""}

        candles = list(reversed(res["data"]))
        only_confirmed = bool(SETTINGS.get("only_confirmed", True))
        latest_live_close = safe_float(candles[-1][4], 0.0)
        if live_tick_price is not None and live_tick_price > 0:
            latest_live_close = live_tick_price

        use_candles = candles[:-1] if (only_confirmed and len(candles) >= 3) else candles

        highs = [safe_float(c[2]) for c in use_candles]
        lows = [safe_float(c[3]) for c in use_candles]
        closes = [safe_float(c[4]) for c in use_candles]

        if (not only_confirmed) and live_tick_price is not None and live_tick_price > 0 and len(closes) >= 1:
            closes[-1] = live_tick_price
            highs[-1] = max(highs[-1], live_tick_price)
            lows[-1] = min(lows[-1], live_tick_price)

        sar_start = safe_float(SETTINGS.get("sar_start"), 0.043)
        sar_inc = safe_float(SETTINGS.get("sar_inc"), 0.043)
        sar_max = safe_float(SETTINGS.get("sar_max"), 0.340)
        atr_len = max(1, int(SETTINGS.get("atr_len", 14)))
        exit_mode = str(SETTINGS.get("exit_mode", "SAR_RED_DOT")).upper()
        t3_len = max(1, int(SETTINGS.get("t3_len", 8)))
        t3_vf = safe_float(SETTINGS.get("t3_vfactor"), 0.7)
        early_enabled = bool(SETTINGS.get("early_entry_enabled", False))
        early_dist_pct = safe_float(SETTINGS.get("early_entry_dist_pct"), 0.15)

        sar_series, bull_series = calc_parabolic_sar_series(highs, lows, closes, sar_start, sar_inc, sar_max)
        atr_series = calc_atr_series(highs, lows, closes, atr_len)

        idx = len(closes) - 1
        bar_close_price = closes[idx]
        display_price = latest_live_close if latest_live_close > 0 else bar_close_price
        curr_sar = sar_series[idx]
        curr_atr = atr_series[idx] if atr_series else 0.0

        sar_is_bull = bull_series[idx]
        prev_sar_is_bull = bull_series[idx - 1] if idx >= 1 else sar_is_bull

        sar_turn_bull = sar_is_bull and (not prev_sar_is_bull)

        t3_is_blue, t3_turned_red, curr_t3_val, t3_slope_pct = evaluate_t3_fast_state(
            closes,
            length=t3_len,
            vfactor=t3_vf,
            live_price=None if only_confirmed else display_price,
        )

        dist_under_sar_pct = ((curr_sar - display_price) / display_price * 100.0) if (not sar_is_bull and display_price > 0) else 99.0
        early_sar_buy = early_enabled and (not sar_is_bull) and t3_is_blue and (0.0 < dist_under_sar_pct <= early_dist_pct)

        if exit_mode == "T3_FAST":
            exit_signal_active = t3_turned_red
            sell_reason = f"T3 Fast cervena ({symbol} @ {curr_t3_val:.4f})" if exit_signal_active else ""
        else:
            exit_signal_active = (not sar_is_bull)
            mode_tag = "potvrdena sviecka" if only_confirmed else "ziva sviecka"
            sell_reason = f"SAR cervena bodka ({mode_tag}, {symbol} @ {display_price:.4f})" if exit_signal_active else ""

        is_in_trade = coin_key in ACTIVE_TRADES
        strict_cycle = bool(SETTINGS.get("strict_buy_sell_cycle", True))
        cyc_state = COIN_CYCLE_STATE.get(coin_key, "READY_BUY")

        if is_in_trade:
            cyc_state = "IN_POSITION"
            COIN_CYCLE_STATE[coin_key] = "IN_POSITION"
        elif cyc_state == "IN_POSITION":
            cyc_state = "AWAITING_NEW_BUY"
            COIN_CYCLE_STATE[coin_key] = "AWAITING_NEW_BUY"

        if cyc_state == "AWAITING_NEW_BUY" and (sar_turn_bull or early_sar_buy):
            cyc_state = "READY_BUY"
            COIN_CYCLE_STATE[coin_key] = "READY_BUY"

        final_buy = False
        block_reason = ""
        is_early_used = False

        if not is_in_trade:
            if strict_cycle and cyc_state == "AWAITING_NEW_BUY":
                block_reason = "Caka na novy obrat SAR po predaji (BUY->SELL->BUY)"
            elif not t3_is_blue:
                if sar_turn_bull or early_sar_buy:
                    block_reason = "Zakaz nakupu: T3 Fast ciara je cervena"
            elif sar_turn_bull or early_sar_buy:
                final_buy = True
                is_early_used = early_sar_buy and (not sar_turn_bull)

        sar_state_lbl = "MODRY SAR" if sar_is_bull else "CERVENY SAR"
        t3_state_lbl = "T3 MODRA" if t3_is_blue else "T3 CERVENA"
        sar_dist_pct = ((display_price - curr_sar) / display_price * 100.0) if display_price > 0 else 0.0
        atr_pct = (curr_atr / display_price * 100.0) if display_price > 0 else 0.5

        ai_prob, ai_reason = compute_ai_trade_probability(
            coin=coin_key,
            sar_dist_pct=sar_dist_pct,
            t3_slope_pct=t3_slope_pct,
            is_early_entry=is_early_used,
            atr_pct=atr_pct,
        )

        ai_ctx = {
            "sar_dist_pct": sar_dist_pct,
            "t3_slope_pct": t3_slope_pct,
            "is_early_entry": is_early_used,
            "atr_pct": atr_pct,
            "ai_prob": ai_prob,
            "ai_reason": ai_reason,
        }

        use_be = bool(SETTINGS.get("use_breakeven", True))
        use_ttp = bool(SETTINGS.get("use_ttp", True))
        ttp_trail_pct = safe_float(SETTINGS.get("ttp_trail_pct"), 0.35)
        tp_pct_val = safe_float(SETTINGS.get("tp_pct"), 1.30)
        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", True))
        fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.50)
        use_trailing = bool(SETTINGS.get("use_trailing", False))
        trail_pct = safe_float(SETTINGS.get("trail_pct"), 1.50)

        if is_in_trade:
            t_ref = ACTIVE_TRADES[coin_key]
            trade_status_txt = f"{safe_float(t_ref.get('entry_price')):.4f}"
            be_status_txt = f"{safe_float(t_ref.get('entry_price')):.4f}" if (use_be and t_ref.get("be_active", False)) else ("CAKA" if use_be else "VYPNUTY")
            ttp_stop_live = t_ref.get("ttp_stop_price")
            ttp_status_txt = f"{safe_float(ttp_stop_live):.4f}" if (use_ttp and t_ref.get("ttp_active", False) and ttp_stop_live) else (f"@{tp_pct_val}%" if use_ttp else "VYPNUTY")
            if bool(t_ref.get("use_fixed_sl", False)) and safe_float(t_ref.get("fixed_sl_price"), 0.0) > 0:
                ts_status_txt = f"SL {safe_float(t_ref.get('fixed_sl_price')):.4f}"
            elif use_trailing and safe_float(t_ref.get("trail_stop_price"), 0.0) > 0:
                ts_status_txt = f"TS {safe_float(t_ref.get('trail_stop_price')):.4f}"
            else:
                ts_status_txt = f"SAR {curr_sar:.4f}"
        else:
            trade_status_txt = "---"
            be_status_txt = f"+{safe_float(SETTINGS.get('be_trigger_pct'), 0.50):.2f}%" if use_be else "VYPNUTY"
            ttp_status_txt = f"+{tp_pct_val}% / -{ttp_trail_pct}%" if use_ttp else "VYPNUTY"
            ts_status_txt = f"SL -{fixed_sl_pct}%" if use_fixed_sl else (f"TS -{trail_pct}%" if use_trailing else f"SAR {curr_sar:.4f}")

        if is_in_trade:
            if exit_signal_active:
                exec_sig = "SELL (CERVENA SAR)"
                status_color = "red"
                sig_code = "SELL"
            else:
                exec_sig = "DRZ (CAKA NA CERVENU SAR)"
                status_color = "cyan"
                sig_code = "HOLD"
        elif final_buy:
            buy_lbl = "BUY (SKORSI SAR + T3)" if is_early_used else "BUY (MODRY SAR + T3)"
            exec_sig = f"{buy_lbl} · DEMO BLOK" if is_demo_cooldown else buy_lbl
            status_color = "green"
            sig_code = "BUY"
        elif not t3_is_blue:
            exec_sig = f"{sar_state_lbl} · T3 CERVENA (STOP)"
            status_color = "red"
            sig_code = "T3_RED_BLOCK"
        elif strict_cycle and cyc_state == "AWAITING_NEW_BUY":
            exec_sig = "PO PREDAJI · CAKA NA NOVY BUY"
            status_color = "yellow"
            sig_code = "WAIT_SELL_CYCLE"
        else:
            exec_sig = f"{sar_state_lbl} · {t3_state_lbl}"
            status_color = "muted"
            sig_code = "WAIT"

        MARKET_SCANNER_CACHE[coin_key] = {
            "symbol": symbol,
            "price": round(display_price, 5),
            "sar_val": round(curr_sar, 5),
            "t3_val": round(curr_t3_val, 5),
            "atr_val": round(curr_atr, 5),
            "oscillator": round(sar_dist_pct, 2),
            "sar_state": f"{sar_state_lbl} | {t3_state_lbl}",
            "impulse": f"{sar_state_lbl} | {t3_state_lbl}",
            "ai_score": f"{ai_prob:.0f}% (AI)",
            "ai_prob_num": ai_prob,
            "ai_reason": ai_reason,
            "ai_ctx": ai_ctx,
            "trade_status": trade_status_txt,
            "be_status": be_status_txt,
            "ttp_status": ttp_status_txt,
            "ts_status": ts_status_txt,
            "cycle_state": cyc_state,
            "status_color": status_color,
            "exec_signal": exec_sig,
            "signal": sig_code,
            "demo_unsupported": is_demo_cooldown,
        }

        return {
            "buy": False if exit_only_for_active else final_buy,
            "sell": exit_signal_active,
            "sell_reason": sell_reason,
            "sar_val": curr_sar,
            "t3_val": curr_t3_val,
            "atr_val": curr_atr,
            "block_reason": block_reason,
            "ai_prob": ai_prob,
            "ai_reason": ai_reason,
            "ai_ctx": ai_ctx,
            "is_early": is_early_used,
        }
    except Exception as e:
        log_event(f"Vynimka pri SAR vyhodnocovani {symbol}: {e}")
        return {"buy": False, "sell": False, "sell_reason": "", "sar_val": 0.0, "atr_val": 0.0, "block_reason": ""}


async def evaluate_sar_long_strategy(
    symbol: str,
    bar_tf: str = "30m",
    exit_only_for_active: bool = False,
    live_tick_price: float | None = None,
) -> dict:
    return await asyncio.to_thread(
        evaluate_sar_long_strategy_sync,
        symbol,
        bar_tf,
        exit_only_for_active,
        live_tick_price,
    )


async def execute_autonomous_buy(
    okx_symbol: str,
    atr_val: float = 0.0,
    source_tag: str = "SAR_AUTO",
    ai_ctx: dict | None = None,
):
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

        live_ref_price = safe_float(ticker_res["data"][0]["last"])
        if live_ref_price <= 0:
            return

        raw_amount = safe_budget / live_ref_price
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

        ord_id = ""
        if order_res.get("data") and isinstance(order_res["data"], list):
            ord_id = str(order_res["data"][0].get("ordId", "")).strip()

        # Nacitanie skutocnej ceny plnenia (avgPx) a poplatku priamo z OKX objednavky
        real_fill_price, real_fill_sz, real_entry_fee = await fetch_order_fill_details(
            okx_symbol,
            ord_id,
            live_ref_price,
            float(formatted_sz),
        )
        slippage_pct = ((real_fill_price - live_ref_price) / live_ref_price * 100.0) if live_ref_price > 0 else 0.0

        coin_amount = real_fill_sz
        actual_spent_usdc = coin_amount * real_fill_price
        entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
        if real_entry_fee > 0:
            entry_fee_est = round(real_entry_fee, 4)
            total_fee_est = round(real_entry_fee * 2.0, 4)

        init_net_usdc = -total_fee_est
        init_net_pct = (init_net_usdc / actual_spent_usdc * 100.0) if actual_spent_usdc > 0 else 0.0

        use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", True))
        fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.50)
        fixed_sl_price = (real_fill_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None

        use_atr_risk = bool(SETTINGS.get("use_atr_risk", False))
        use_ttp = bool(SETTINGS.get("use_ttp", True))
        ttp_trail_pct = safe_float(SETTINGS.get("ttp_trail_pct"), 0.35)
        atr_sl_mult = safe_float(SETTINGS.get("atr_sl_mult"), 1.5)
        tp_pct_val = safe_float(SETTINGS.get("tp_pct"), 1.30)
        be_trig_val = safe_float(SETTINGS.get("be_trigger_pct"), 0.50)
        atr_sl_price = (real_fill_price - atr_val * atr_sl_mult) if (use_atr_risk and atr_val > 0) else None
        tp_price = (real_fill_price * (1.0 + (tp_pct_val / 100.0))) if (tp_pct_val > 0) else None

        ctx = ai_ctx or {}
        ai_prob = safe_float(ctx.get("ai_prob"), 55.0)

        ACTIVE_TRADES[coin_name] = {
            "entry_price": real_fill_price,
            "live_ref_price": live_ref_price,
            "entry_slippage_pct": round(slippage_pct, 3),
            "current_price": real_fill_price,
            "highest_price": real_fill_price,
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
            "opened_ts": now_ts,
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
            "ai_ctx": ctx,
        }
        COIN_CYCLE_STATE[coin_name] = "IN_POSITION"
        save_persistent_data()

        tp_part = f" | BE +{be_trig_val}% | TTP +{tp_pct_val}%/-{ttp_trail_pct}%" if (use_ttp and tp_price) else ""
        fixed_sl_info = f" | SL -{fixed_sl_pct}%" if (use_fixed_sl and fixed_sl_price) else ""
        log_event(
            f"NAKUP [SAR + T3 Modra · AI {ai_prob:.0f}% · {source_tag}] [{CURRENT_TIMEFRAME}]: {okx_symbol} | "
            f"Fill avgPx: {real_fill_price:.4f} (Live: {live_ref_price:.4f}, sklz {slippage_pct:+.2f}%) | "
            f"Investicia: {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}{tp_part}{fixed_sl_info}",
            persist=True,
        )
        send_telegram_msg(
            f"<b>NAKUP [SAR + T3 Modra · TF: {CURRENT_TIMEFRAME}]</b>\n"
            f"<b>Pár:</b> {okx_symbol}\n"
            f"<b>Real Fill (avgPx):</b> {real_fill_price:.4f} (sklz {slippage_pct:+.2f}%)\n"
            f"<b>AI odhad úspechu:</b> {ai_prob:.1f}%\n"
            f"<b>Investícia:</b> {actual_spent_usdc:.2f} {ACTIVE_BALANCE_CCY}\n"
            f"<b>Ochrana:</b> BE +{be_trig_val}% | TTP +{tp_pct_val}% / -{ttp_trail_pct}% | SL -{fixed_sl_pct}%"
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
            live_ref_p = safe_float(ticker_res["data"][0]["last"]) if ticker_res.get("code") == "0" and ticker_res.get("data") else safe_float(trade.get("current_price"), trade["entry_price"])

            lot_sz = trade.get("lot_sz", 0.01)
            min_sz = trade.get("min_sz", 0.01)
            sell_amount = safe_float(trade["amount"], 0.0)

            real_avail = await fetch_coin_available_balance(coin_upper)
            if real_avail is not None:
                if real_avail < min_sz:
                    log_event(f"Pozicia {symbol} uz nema predajny zostatok na OKX ({real_avail} < {min_sz}) - uvolnujem.", persist=False)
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

            sell_ord_id = ""
            if sell_res.get("data") and isinstance(sell_res["data"], list):
                sell_ord_id = str(sell_res["data"][0].get("ordId", "")).strip()

            # Nacitanie skutocnej predajnej ceny (avgPx) z OKX objednavky
            real_exit_p, real_sold_sz, real_exit_fee = await fetch_order_fill_details(
                symbol,
                sell_ord_id,
                live_ref_p,
                float(fmt_sz),
            )

            sell_ok = True
            entry_p = safe_float(trade["entry_price"], real_exit_p)
            gross_pnl_pct = ((real_exit_p - entry_p) / entry_p) * 100.0 if entry_p > 0 else 0.0
            invested = safe_float(trade.get("invested_usdc"), real_sold_sz * entry_p)
            gross_pnl_usdc = (real_exit_p - entry_p) * real_sold_sz
            exit_val_usdc = max(0.0, real_exit_p * real_sold_sz)

            _, _, sim_total_fee = calc_simulated_fee_metrics(invested, exit_val_usdc)
            entry_fee_actual = safe_float(trade.get("entry_fee_usdc"), 0.0)
            if real_exit_fee > 0:
                total_fee_usdc = round(entry_fee_actual + real_exit_fee, 4)
            else:
                total_fee_usdc = sim_total_fee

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

            record_ai_learning_outcome(
                symbol=symbol,
                tf=str(trade.get("tf", CURRENT_TIMEFRAME)),
                entry_price=entry_p,
                exit_price=real_exit_p,
                pnl_pct=pnl_pct,
                pnl_usdc=pnl_usdc,
                reason=reason,
                entry_context=trade.get("ai_ctx", {}),
                source_type="REAL",
            )

            LAST_TRADE_TIME[coin_upper] = time.time()
            COIN_CYCLE_STATE[coin_upper] = "AWAITING_NEW_BUY"
            log_event(
                f"{result_square} Uzavreta pozicia ({reason}) pre {symbol} | "
                f"Fill: {entry_p:.4f} -> {real_exit_p:.4f} | Cisty PnL: {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $) -> caka na novy SAR BUY",
                persist=False,
            )
            send_telegram_msg(
                f"{result_square} <b>UZAVRETA POZICIA ({reason})</b>\n"
                f"<b>Pár:</b> {symbol}\n"
                f"<b>Fill:</b> {entry_p:.4f} → {real_exit_p:.4f}\n"
                f"<b>Čistý PnL:</b> {pnl_pct:+.2f}% ({pnl_usdc:+.2f} $)"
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
                CURRENT_STAGE = f"STAV: Bot aktivny ({CURRENT_TIMEFRAME} · Real Fill · BE +{SETTINGS.get('be_trigger_pct', 0.5)}% · TTP +{SETTINGS.get('tp_pct', 1.3)}%/-{SETTINGS.get('ttp_trail_pct', 0.35)}% · SL -{SETTINGS.get('fixed_sl_pct', 1.5)}%). Cakam..."
            else:
                CURRENT_STAGE = "STAV: Bot pozastaveny."
            await asyncio.sleep(3)
            continue

        try:
            tf_str = CURRENT_TIMEFRAME.lower()
            use_be = bool(SETTINGS.get("use_breakeven", True))
            be_trig = safe_float(SETTINGS.get("be_trigger_pct"), 0.50)
            use_ts = bool(SETTINGS.get("use_trailing", False))
            ts_pct = safe_float(SETTINGS.get("trail_pct"), 1.50)
            use_atr_risk = bool(SETTINGS.get("use_atr_risk", False))
            tp_pct_now = safe_float(SETTINGS.get("tp_pct"), 1.30)
            use_ttp_now = bool(SETTINGS.get("use_ttp", True))
            ttp_trail_pct_now = max(0.01, safe_float(SETTINGS.get("ttp_trail_pct"), 0.35))
            anti_whipsaw_sec = safe_float(SETTINGS.get("anti_whipsaw_sec"), 600.0)
            # Rezerva na nakupny + predajny poplatok + maly demo sklz (cca +0.15% nad nakupom)
            fee_buffer_pct = (safe_float(SETTINGS.get("taker_fee_pct"), 0.05) * 3.0) if SETTINGS.get("simulate_fees", True) else 0.05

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

                be_floor_price = entry_p * (1.0 + (fee_buffer_pct / 100.0))

                # 1. Trailing Take Profit (2. stupen ochrany: po dosiahnuti +1.30% uzamkne zisk s odstupom -0.35%)
                if use_ttp_now and tp_p > 0:
                    if not trade.get("ttp_active", False) and highest_p >= tp_p:
                        trade["ttp_active"] = True
                        log_event(
                            f"TTP aktivovany pre {symbol} po dosiahnuti +{tp_pct_now:.2f}% ({tp_p:.4f}) | Max: {highest_p:.4f} | Odstup: -{ttp_trail_pct_now:.2f}%",
                            persist=True,
                        )
                    if trade.get("ttp_active", False):
                        raw_ttp_stop = highest_p * (1.0 - (ttp_trail_pct_now / 100.0))
                        ttp_stop_p = max(raw_ttp_stop, be_floor_price)
                        trade["ttp_stop_price"] = ttp_stop_p
                        if current_price <= ttp_stop_p:
                            peak_gain_pct = ((highest_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
                            await close_trade_position(
                                coin,
                                f"TTP uzamknuty zisk (odstup -{ttp_trail_pct_now:.2f}% z maxima +{peak_gain_pct:.2f}%)",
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

                # 2. Skory Break-Even (1. stupen ochrany: pri +0.50% posunie stopku na vstup + poplatky)
                if use_be and not trade.get("be_active", False):
                    if highest_p >= entry_p * (1.0 + (be_trig / 100.0)):
                        trade["be_active"] = True
                        log_event(
                            f"Skory Break-Even aktivovany pre {symbol} pri +{be_trig:.2f}% -> ochrana na nule ({be_floor_price:.4f}).",
                            persist=True,
                        )

                if use_be and trade.get("be_active", False) and current_price <= be_floor_price:
                    await close_trade_position(coin, "Break-Even Exit (uzavrete na urovni nakupu + poplatky)")
                    continue

                # 3. Havarijny Stop-Loss (-1.50% - len ak obchod nikdy nedosiahol ani +0.50% pre BE)
                use_fixed_sl_now = bool(SETTINGS.get("use_fixed_sl", True))
                fixed_sl_pct_now = safe_float(SETTINGS.get("fixed_sl_pct"), 1.50)
                fixed_sl_price_now = entry_p * (1.0 - (fixed_sl_pct_now / 100.0))
                trade["use_fixed_sl"] = use_fixed_sl_now
                trade["fixed_sl_pct"] = fixed_sl_pct_now
                trade["fixed_sl_price"] = fixed_sl_price_now

                if use_fixed_sl_now and current_price <= fixed_sl_price_now:
                    await close_trade_position(coin, f"Havarijny Stop-Loss (-{fixed_sl_pct_now}%)")
                    continue

                # 4. Klasicky Trailing Stop (ak je zapnuty)
                if use_ts and highest_p > entry_p:
                    ts_stop = highest_p * (1.0 - (ts_pct / 100.0))
                    if use_be and trade.get("be_active", False):
                        ts_stop = max(ts_stop, be_floor_price)
                    trade["trail_stop_price"] = ts_stop
                    if current_price <= ts_stop:
                        await close_trade_position(coin, f"Trailing Stop (-{ts_pct}% z maxima)")
                        continue
                else:
                    trade["trail_stop_price"] = None

                # 5. Predaj na potvrdenom SAR signale (po uplynuti 10-min zamku)
                age_sec = time.time() - safe_float(trade.get("opened_ts"), 0.0)
                sig = await evaluate_sar_long_strategy(
                    symbol,
                    bar_tf=tf_str,
                    exit_only_for_active=True,
                    live_tick_price=current_price,
                )
                if sig.get("sell", False) and age_sec >= anti_whipsaw_sec:
                    sell_rsn = sig.get("sell_reason") or "Cervena SAR bodka (SELL)"
                    log_event(f"SIGNAL PREDAJA [{symbol}]: {sell_rsn} -> odosielam okamzity predaj.")
                    await close_trade_position(coin, sell_rsn)
                    continue

                CURRENT_STAGE = f"STAV: Pozicii: {len(ACTIVE_TRADES)} | {symbol} ({pnl_pct:+.2f}%)"
                await asyncio.sleep(0.25)
        except Exception as e:
            log_event(f"Chyba v monitore pozicii: {e}")
        await asyncio.sleep(3)


def update_confirmed_market_regime(raw_regime: str, raw_sideways: bool, required_streak: int = 2) -> tuple[str, bool]:
    global MARKET_REGIME, IS_SIDEWAYS_MARKET, REGIME_CONFIRM_STREAK, PENDING_MARKET_REGIME
    normalized = "SIDEWAYS" if raw_sideways else str(raw_regime or "BULL").upper()
    if normalized == MARKET_REGIME:
        PENDING_MARKET_REGIME = normalized
        REGIME_CONFIRM_STREAK = 0
        return MARKET_REGIME, (MARKET_REGIME == "SIDEWAYS")

    if normalized == PENDING_MARKET_REGIME:
        REGIME_CONFIRM_STREAK += 1
    else:
        PENDING_MARKET_REGIME = normalized
        REGIME_CONFIRM_STREAK = 1

    if REGIME_CONFIRM_STREAK >= max(1, required_streak):
        old_reg = MARKET_REGIME
        MARKET_REGIME = normalized
        IS_SIDEWAYS_MARKET = (MARKET_REGIME == "SIDEWAYS")
        REGIME_CONFIRM_STREAK = 0
        log_event(f"Zmena trzoveho rezimu: {old_reg} -> {MARKET_REGIME}", persist=True)

    return MARKET_REGIME, (MARKET_REGIME == "SIDEWAYS")


def is_auto_buy_blocked_by_regime() -> tuple[bool, str]:
    if not bool(SETTINGS.get("block_bear_sideways_buys", True)):
        return False, ""
    if IS_SIDEWAYS_MARKET or MARKET_REGIME == "SIDEWAYS":
        return True, "Bocny trh (SIDEWAYS) - automaticke nakupy pozastavene"
    if MARKET_REGIME == "BEAR":
        return True, "Medvedi trh (BEAR) - automaticke nakupy pozastavene"
    return False, ""


async def autonomous_scanner_loop():
    global IS_SIDEWAYS_MARKET, MARKET_REGIME, AI_LIVE_ADVICE_TOP3
    await asyncio.sleep(3)
    log_event(f"Autonomny SAR + AI skener spusteny pre {len(TOP_LIQUID_SYMBOLS)} symbolov (Prioritny TF: {CURRENT_TIMEFRAME}).")
    while True:
        try:
            _prune_old_logs()
            tf_str = CURRENT_TIMEFRAME.lower()
            max_allowed = int(SETTINGS.get("max_parallel", 1))

            raw_regime, raw_sideways = await get_market_regime_and_sideways(tf_str)
            regime_now, sideways_now = update_confirmed_market_regime(raw_regime, raw_sideways, required_streak=2)
            regime_blocked, regime_block_reason = is_auto_buy_blocked_by_regime()

            can_buy_now = (
                IS_BOT_ACTIVE
                and (not regime_blocked)
                and (len(ACTIVE_TRADES) < max_allowed)
                and (await check_btc_health())
            )

            candidates_for_ai: list[dict] = []

            for symbol in list(TOP_LIQUID_SYMBOLS):
                if symbol in EXCLUDED_SYMBOLS:
                    continue
                coin_name = symbol.split("-")[0].upper()
                now_ts = time.time()

                sig = await evaluate_sar_long_strategy(symbol, bar_tf=tf_str, exit_only_for_active=False)
                update_shadow_trades_from_scanner()

                sc_item = MARKET_SCANNER_CACHE.get(coin_name, {})
                if sc_item and safe_float(sc_item.get("price"), 0.0) > 0:
                    candidates_for_ai.append({
                        "symbol": symbol,
                        "coin": coin_name,
                        "price": sc_item.get("price", 0.0),
                        "ai_prob": safe_float(sc_item.get("ai_prob_num"), 50.0),
                        "ai_reason": sc_item.get("ai_reason", ""),
                        "signal": sc_item.get("signal", "WAIT"),
                        "exec_signal": sc_item.get("exec_signal", ""),
                    })

                if now_ts < DEMO_REJECTED_COOLDOWN.get(symbol, 0.0):
                    await asyncio.sleep(0.15)
                    continue

                if regime_blocked:
                    if sig.get("buy", False):
                        log_block_throttled(symbol, regime_block_reason, cooldown_sec=300.0)
                    await asyncio.sleep(0.15)
                    continue

                if not can_buy_now or len(ACTIVE_TRADES) >= max_allowed or coin_name in ACTIVE_TRADES:
                    await asyncio.sleep(0.15)
                    continue

                if coin_name in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[coin_name] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 60)):
                    continue

                if sig.get("buy", False):
                    maybe_send_ai_telegram_advice(
                        symbol=symbol,
                        tf=CURRENT_TIMEFRAME,
                        price=safe_float(sc_item.get("price"), 0.0),
                        ai_prob=safe_float(sig.get("ai_prob"), 55.0),
                        reason_txt=str(sig.get("ai_reason", "")),
                    )
                    await execute_autonomous_buy(
                        symbol,
                        atr_val=safe_float(sig.get("atr_val"), 0.0),
                        source_tag="SAR_EARLY_AUTO" if sig.get("is_early") else "SAR_AUTO",
                        ai_ctx=sig.get("ai_ctx", {}),
                    )
                elif sig.get("block_reason"):
                    log_block_throttled(symbol, sig["block_reason"], cooldown_sec=180.0)

                await asyncio.sleep(0.20)

            candidates_for_ai.sort(key=lambda x: (1 if x["signal"] == "BUY" else 0, x["ai_prob"]), reverse=True)
            AI_LIVE_ADVICE_TOP3 = candidates_for_ai[:3]

            for top_item in AI_LIVE_ADVICE_TOP3:
                if top_item["signal"] == "BUY":
                    maybe_send_ai_telegram_advice(
                        symbol=top_item["symbol"],
                        tf=CURRENT_TIMEFRAME,
                        price=safe_float(top_item["price"], 0.0),
                        ai_prob=safe_float(top_item["ai_prob"], 55.0),
                        reason_txt=str(top_item["ai_reason"]),
                    )

            pick = await scan_top_gainers_ai(tf_str)
            if pick and pick.get("can_buy") and regime_blocked:
                g_sym = str(pick.get("symbol", "")).upper()
                if g_sym:
                    log_block_throttled(g_sym, f"Top Gainer ({regime_block_reason})", cooldown_sec=300.0)
            elif can_buy_now and len(ACTIVE_TRADES) < max_allowed and pick and pick.get("can_buy"):
                g_sym = str(pick.get("symbol", "")).upper()
                g_coin = str(pick.get("coin", "")).upper()
                now_ts = time.time()
                if (
                    g_sym
                    and g_coin
                    and g_sym not in EXCLUDED_SYMBOLS
                    and g_coin not in ACTIVE_TRADES
                    and now_ts >= DEMO_REJECTED_COOLDOWN.get(g_sym, 0.0)
                    and not (g_coin in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[g_coin] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 60)))
                ):
                    await execute_autonomous_buy(
                        g_sym,
                        atr_val=safe_float(pick.get("atr_val"), 0.0),
                        source_tag="TOP_GAINER_SAR",
                        ai_ctx={"ai_prob": pick.get("ai_score", 60.0), "ai_reason": pick.get("risk_note", "")},
                    )
        except Exception as e:
            log_event(f"Chyba v autonomnom skeneri: {e}")
        await asyncio.sleep(8)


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
        f"Autonomny APEX BOT ({len(TOP_LIQUID_SYMBOLS)} symbolov · TF {CURRENT_TIMEFRAME} · Real Fill · BE +{SETTINGS.get('be_trigger_pct', 0.5)}% · TTP +{SETTINGS.get('tp_pct', 1.3)}%/-{SETTINGS.get('ttp_trail_pct', 0.35)}% · SL -{SETTINGS.get('fixed_sl_pct', 1.5)}%) spusteny",
        persist=True,
    )
    monitor_task = asyncio.create_task(positions_exit_monitor_loop())
    scanner_task = asyncio.create_task(autonomous_scanner_loop())
    updater_task = asyncio.create_task(top_symbols_updater_loop())
    send_telegram_msg(
        f"🚀 <b>APEX BOT SPUSTENÝ</b>\n"
        f"<b>Prioritný TF:</b> {CURRENT_TIMEFRAME} | <b>Párov:</b> {len(TOP_LIQUID_SYMBOLS)}\n"
        f"<b>Stratégia:</b> Potvrdený Modrý SAR + T3 Modrá | Predaj: Potvrdený Červený SAR\n"
        f"<b>2-stupňová ochrana:</b> Skory BE +{SETTINGS.get('be_trigger_pct', 0.5)}% (na nulu) -> TTP +{SETTINGS.get('tp_pct', 1.3)}% / -{SETTINGS.get('ttp_trail_pct', 0.35)}% | SL -{SETTINGS.get('fixed_sl_pct', 1.5)}%\n"
        f"<b>Exekúcia:</b> Skutočná cena plnenia OKX (avgPx)"
    )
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
        apply_default_preset_settings(force_overwrite=False)
        regime_now, sideways_now = await get_market_regime_and_sideways(tf_lower)
        MARKET_REGIME = regime_now
        IS_SIDEWAYS_MARKET = sideways_now
        save_persistent_data()
        log_event(f"Casovy ramec (TF) zmeneny na: {CURRENT_TIMEFRAME}", persist=True)
        return JSONResponse({
            "status": "success",
            "tf": CURRENT_TIMEFRAME,
            "market_regime": regime_now,
            "preset_applied": False,
            "settings": get_strategy_settings_dict(),
        })
    return JSONResponse({"status": "error", "message": "Neplatny casovy ramec."})


@app.post("/api/scan-top-gainers")
async def api_scan_top_gainers():
    pick = await scan_top_gainers_ai(CURRENT_TIMEFRAME.lower())
    max_allowed = int(SETTINGS.get("max_parallel", 1))
    regime_blocked, regime_block_reason = is_auto_buy_blocked_by_regime()
    can_buy_now = IS_BOT_ACTIVE and (not regime_blocked) and (len(ACTIVE_TRADES) < max_allowed) and (await check_btc_health())
    if pick and pick.get("can_buy") and regime_blocked:
        log_block_throttled(str(pick.get("symbol", "TOP_GAINER")).upper(), regime_block_reason, cooldown_sec=180.0)
    elif can_buy_now and len(ACTIVE_TRADES) < max_allowed and pick and pick.get("can_buy"):
        g_sym = str(pick.get("symbol", "")).upper()
        g_coin = str(pick.get("coin", "")).upper()
        now_ts = time.time()
        if (
            g_sym
            and g_coin
            and g_sym not in EXCLUDED_SYMBOLS
            and g_coin not in ACTIVE_TRADES
            and now_ts >= DEMO_REJECTED_COOLDOWN.get(g_sym, 0.0)
            and not (g_coin in LAST_TRADE_TIME and (now_ts - LAST_TRADE_TIME[g_coin] < safe_float(SETTINGS.get("reentry_cooldown_sec"), 60)))
        ):
            await execute_autonomous_buy(
                g_sym,
                atr_val=safe_float(pick.get("atr_val"), 0.0),
                source_tag="TOP_GAINER_SAR",
                ai_ctx={"ai_prob": pick.get("ai_score", 60.0), "ai_reason": pick.get("risk_note", "")},
            )
    return JSONResponse({"status": "success", "pick": pick, "top_gainers": TOP_GAINER_SCANNER_CACHE})


@app.post("/api/clean-reset-learning")
async def api_clean_reset_learning():
    """Uplny reset celej APEX stranky od zaciatku (historia, shadow, AI pamat, cykly, logy)."""
    global CURRENT_TIMEFRAME, CLOSED_TRADES_HISTORY, SYSTEM_LOG_ENTRIES, SYSTEM_LOG_24H_ENTRIES, SYSTEM_LOGS
    global SHADOW_OPEN_TRADES, SHADOW_CLOSED_TRADES, AI_MEMORY_DATA, AI_LIVE_ADVICE_TOP3
    global LAST_TRADE_TIME, DEMO_REJECTED_COOLDOWN, MARKET_SCANNER_CACHE

    CURRENT_TIMEFRAME = "30M"
    apply_default_preset_settings(force_overwrite=True)
    CLOSED_TRADES_HISTORY.clear()
    SHADOW_OPEN_TRADES.clear()
    SHADOW_CLOSED_TRADES.clear()
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOG_24H_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_TRADE_TIME.clear()
    DEMO_REJECTED_COOLDOWN.clear()
    MARKET_SCANNER_CACHE.clear()
    AI_LIVE_ADVICE_TOP3.clear()

    AI_MEMORY_DATA["observations"] = []
    AI_MEMORY_DATA["coin_stats"] = {}
    AI_MEMORY_DATA["tg_recommendations"] = {}
    AI_MEMORY_DATA["tg_eval_history"] = []

    COIN_CYCLE_STATE.clear()
    for sym in TOP_LIQUID_SYMBOLS:
        c_key = sym.split("-")[0].upper()
        if c_key in ACTIVE_TRADES:
            COIN_CYCLE_STATE[c_key] = "IN_POSITION"
        else:
            COIN_CYCLE_STATE[c_key] = "READY_BUY"

    save_persistent_data()
    log_event("UPLNY RESET STRANKY (30M TF · BE +0.5% · TTP +1.3%/-0.35% · SL -1.5%): Vsetko vynulovane!", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/clear-logs")
async def api_clear_logs():
    global LAST_LOG_PRUNE_STR
    SYSTEM_LOG_ENTRIES.clear()
    SYSTEM_LOGS.clear()
    LAST_LOG_PRUNE_STR = get_sk_time_str()
    log_event("Systemove logy precistene.", persist=True)
    return JSONResponse({"status": "success"})


@app.post("/api/toggle-regime-filter")
async def toggle_regime_filter():
    SETTINGS["block_bear_sideways_buys"] = not SETTINGS.get("block_bear_sideways_buys", True)
    status_str = "ZAPNUTY" if SETTINGS["block_bear_sideways_buys"] else "VYPNUTY"
    save_persistent_data()
    log_event(f"Filter zakazu nakupov pri BEAR/SIDEWAYS: {status_str}", persist=True)
    return JSONResponse({
        "status": "success",
        "block_bear_sideways_buys": SETTINGS["block_bear_sideways_buys"],
        "market_regime": MARKET_REGIME,
    })


@app.get("/api/download-logs-24h")
async def download_logs_24h(fmt: str = "log", category: str = "ALL"):
    now_ts = time.time()
    _prune_old_logs(now_ts)
    cutoff_24h = now_ts - LOG_24H_RETENTION_SEC
    cat_filter = str(category or "ALL").upper().strip()

    entries_24h = [
        e for e in reversed(SYSTEM_LOG_24H_ENTRIES)
        if safe_float(e.get("ts"), 0.0) >= cutoff_24h
        and (cat_filter == "ALL" or str(e.get("category", "")).upper() == cat_filter)
    ]

    try:
        sk_tz = ZoneInfo("Europe/Bratislava")
    except Exception:
        sk_tz = timezone(timedelta(hours=1))
    stamp = datetime.now(sk_tz).strftime("%Y-%m-%d_%H-%M")

    if str(fmt).lower() == "json":
        payload = {
            "exported_at": datetime.now(sk_tz).isoformat(),
            "window_hours": 24,
            "market_regime": MARKET_REGIME,
            "block_bear_sideways_buys": bool(SETTINGS.get("block_bear_sideways_buys", True)),
            "count": len(entries_24h),
            "entries": entries_24h,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        filename = f"apex_sar_logs_24h_{stamp}.json"
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    header_lines = [
        f"=== APEX SAR BOT - EXPORT LOGOV ZA POSLEDNYCH 24H ({stamp}) ===",
        f"Aktualny rezim trhu: {MARKET_REGIME} | Filter BEAR/SIDEWAYS: {'ON' if SETTINGS.get('block_bear_sideways_buys', True) else 'OFF'}",
        f"Kategoria: {cat_filter} | Pocet zaznamov: {len(entries_24h)}",
        "=" * 72,
        "",
    ]
    body_lines = [e.get("line", "") for e in entries_24h if e.get("line")]
    if not body_lines:
        body_lines = ["Ziadne zaznamy v 24h okne pre zvoleny filter."]
    content = "\n".join(header_lines + body_lines) + "\n"
    filename = f"apex_sar_logs_24h_{stamp}.log"
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/update-strategy-settings")
async def update_strategy_settings(request: Request):
    global MARKET_SCANNER_CACHE
    try:
        p = await request.json()
        SETTINGS["sar_start"] = max(0.001, min(0.5, float(p.get("sar_start", SETTINGS["sar_start"]))))
        SETTINGS["sar_inc"] = max(0.001, min(0.5, float(p.get("sar_inc", SETTINGS["sar_inc"]))))
        SETTINGS["sar_max"] = max(SETTINGS["sar_start"], min(1.0, float(p.get("sar_max", SETTINGS["sar_max"]))))

        req_mode = str(p.get("exit_mode", SETTINGS.get("exit_mode", "SAR_RED_DOT"))).upper().strip()
        if req_mode in {"T3_FAST", "SAR_RED_DOT"}:
            SETTINGS["exit_mode"] = req_mode
        SETTINGS["t3_len"] = max(1, min(100, int(p.get("t3_len", SETTINGS.get("t3_len", 8)))))
        SETTINGS["t3_vfactor"] = max(0.0, min(1.0, float(p.get("t3_vfactor", SETTINGS.get("t3_vfactor", 0.7)))))

        SETTINGS["only_confirmed"] = bool(p.get("only_confirmed", SETTINGS.get("only_confirmed", True)))
        SETTINGS["early_entry_enabled"] = bool(p.get("early_entry_enabled", SETTINGS.get("early_entry_enabled", False)))
        SETTINGS["early_entry_dist_pct"] = max(0.01, min(2.0, float(p.get("early_entry_dist_pct", SETTINGS.get("early_entry_dist_pct", 0.15)))))
        SETTINGS["anti_whipsaw_sec"] = max(0, min(1800, int(p.get("anti_whipsaw_sec", SETTINGS.get("anti_whipsaw_sec", 600)))))
        SETTINGS["strict_buy_sell_cycle"] = bool(p.get("strict_buy_sell_cycle", SETTINGS["strict_buy_sell_cycle"]))

        SETTINGS["use_atr_risk"] = bool(p.get("use_atr_risk", SETTINGS["use_atr_risk"]))
        SETTINGS["atr_len"] = max(1, min(100, int(p.get("atr_len", SETTINGS["atr_len"]))))
        SETTINGS["atr_sl_mult"] = max(0.1, min(20.0, float(p.get("atr_sl_mult", SETTINGS["atr_sl_mult"]))))
        raw_tp = p.get("tp_pct", p.get("atr_tp_mult", SETTINGS.get("tp_pct", 1.30)))
        SETTINGS["tp_pct"] = max(0.05, min(500.0, float(raw_tp)))

        SETTINGS["use_ttp"] = bool(p.get("use_ttp", SETTINGS.get("use_ttp", True)))
        SETTINGS["ttp_trail_pct"] = max(0.01, min(50.0, float(p.get("ttp_trail_pct", SETTINGS.get("ttp_trail_pct", 0.35)))))

        SETTINGS["use_fixed_sl"] = bool(p.get("use_fixed_sl", SETTINGS["use_fixed_sl"]))
        SETTINGS["fixed_sl_pct"] = max(0.1, min(50.0, float(p.get("fixed_sl_pct", SETTINGS["fixed_sl_pct"]))))
        SETTINGS["use_trailing"] = bool(p.get("use_trailing", SETTINGS["use_trailing"]))
        SETTINGS["trail_pct"] = max(0.1, min(50.0, float(p.get("trail_pct", SETTINGS["trail_pct"]))))
        SETTINGS["use_breakeven"] = bool(p.get("use_breakeven", SETTINGS["use_breakeven"]))
        SETTINGS["be_trigger_pct"] = max(0.05, min(50.0, float(p.get("be_trigger_pct", SETTINGS["be_trigger_pct"]))))

        SETTINGS["simulate_fees"] = bool(p.get("simulate_fees", SETTINGS["simulate_fees"]))
        SETTINGS["taker_fee_pct"] = max(0.0, min(2.0, float(p.get("taker_fee_pct", SETTINGS["taker_fee_pct"]))))
        if "shadow_sim_enabled" in p:
            SETTINGS["shadow_sim_enabled"] = bool(p["shadow_sim_enabled"])
        if "ai_tg_notify" in p:
            SETTINGS["ai_tg_notify"] = bool(p["ai_tg_notify"])
        if "ai_tg_min_prob" in p:
            SETTINGS["ai_tg_min_prob"] = max(40.0, min(95.0, float(p["ai_tg_min_prob"])))

        MARKET_SCANNER_CACHE.clear()
        save_persistent_data()
        log_event(f"Nastavenia SAR + AI ulozene (BE: +{SETTINGS['be_trigger_pct']}% · TTP: +{SETTINGS['tp_pct']}% / -{SETTINGS['ttp_trail_pct']}% · SL: -{SETTINGS['fixed_sl_pct']}%).", persist=True)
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

            live_ref_price = safe_float(ticker_res["data"][0]["last"])
            raw_amount = safe_budget / live_ref_price
            lot_sz, min_sz = await get_instrument_rules(okx_symbol)
            formatted_sz = format_amount(raw_amount, lot_sz, min_sz)
            if not formatted_sz:
                return JSONResponse({"status": "error", "message": f"Mnozstvo pod minimom minSz ({min_sz})"})

            order_body = json.dumps({"instId": okx_symbol, "tdMode": "cash", "side": "buy", "ordType": "market", "sz": formatted_sz})
            order_res = await okx_request("POST", "/api/v5/trade/order", order_body)
            if order_res.get("code") != "0":
                return JSONResponse({"status": "error", "message": f"OKX odmietlo prikaz ({order_res.get('msg')})"})

            ord_id = ""
            if order_res.get("data") and isinstance(order_res["data"], list):
                ord_id = str(order_res["data"][0].get("ordId", "")).strip()

            real_fill_price, real_fill_sz, real_entry_fee = await fetch_order_fill_details(
                okx_symbol,
                ord_id,
                live_ref_price,
                float(formatted_sz),
            )
            slippage_pct = ((real_fill_price - live_ref_price) / live_ref_price * 100.0) if live_ref_price > 0 else 0.0

            coin_amount = real_fill_sz
            actual_spent_usdc = coin_amount * real_fill_price
            entry_fee_est, _, total_fee_est = calc_simulated_fee_metrics(actual_spent_usdc, actual_spent_usdc)
            if real_entry_fee > 0:
                entry_fee_est = round(real_entry_fee, 4)
                total_fee_est = round(real_entry_fee * 2.0, 4)

            use_fixed_sl = bool(SETTINGS.get("use_fixed_sl", True))
            fixed_sl_pct = safe_float(SETTINGS.get("fixed_sl_pct"), 1.50)
            fixed_sl_price = (real_fill_price * (1.0 - (fixed_sl_pct / 100.0))) if use_fixed_sl else None
            tp_pct_val = safe_float(SETTINGS.get("tp_pct"), 1.30)
            use_ttp = bool(SETTINGS.get("use_ttp", True))
            ttp_trail_pct = safe_float(SETTINGS.get("ttp_trail_pct"), 0.35)
            tp_price = (real_fill_price * (1.0 + (tp_pct_val / 100.0))) if (tp_pct_val > 0) else None

            sc_ctx = MARKET_SCANNER_CACHE.get(coin_upper, {}).get("ai_ctx", {})

            ACTIVE_TRADES[coin_upper] = {
                "entry_price": real_fill_price,
                "live_ref_price": live_ref_price,
                "entry_slippage_pct": round(slippage_pct, 3),
                "current_price": real_fill_price,
                "highest_price": real_fill_price,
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
                "opened_ts": time.time(),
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
                "ai_ctx": sc_ctx,
            }
            COIN_CYCLE_STATE[coin_upper] = "IN_POSITION"
            save_persistent_data()
            log_event(f"Manualny nakup [{CURRENT_TIMEFRAME}]: {okx_symbol} | Fill avgPx: {real_fill_price:.4f} (sklz {slippage_pct:+.2f}%)", persist=True)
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
    <title>APEX MATRIX_SCALPER_v1_BOT + SAR & AI Poradca (30M Nativny · Real Fill)</title>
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
        .btn-reset-top { border-color: rgba(244, 63, 94, 0.65); color: #fda4af; background: rgba(244, 63, 94, 0.12); }
        .btn-reset-top:hover { background: rgba(244, 63, 94, 0.25); color: #fff; border-color: #f43f5e; }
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
        .status-bar { padding: 9px 14px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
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
        .live-pill { font-size: 0.58rem; padding: 2px 7px; border-radius: 999px; background: var(--accent-emerald-dim); color: var(--accent-emerald); border: 1px solid rgba(16, 185, 129, 0.35); font-weight: 700; }
        .violet-pill { font-size: 0.58rem; padding: 2px 7px; border-radius: 999px; background: var(--accent-violet-dim); color: #d8b4fe; border: 1px solid rgba(168, 85, 247, 0.38); font-weight: 700; }
        .chart-legend { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; font-family: var(--font-mono); font-size: 0.63rem; color: var(--text-secondary); }
        .legend-items { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
        .legend-dot { width: 7px; height: 7px; border-radius: 2px; display: inline-block; margin-right: 4px; }
        .progress-track { width: 100%; height: 6px; background: #0f172a; border-radius: 999px; overflow: hidden; }
        .progress-fill { height: 100%; width: 100%; background: linear-gradient(90deg, var(--accent-amber), var(--accent-cyan), var(--accent-emerald)); border-radius: 999px; }
        .vol-scanner-layout { display: grid; grid-template-columns: 146px 1fr; gap: 12px; align-items: stretch; min-height: 252px; }
        .radar-column { display: flex; flex-direction: column; align-items: center; justify-content: space-between; gap: 8px; }
        .radar-stage { position: relative; width: 142px; height: 142px; border-radius: 50%; background: radial-gradient(circle, rgba(34,211,238,0.14) 0%, rgba(168,85,247,0.05) 55%, #03060f 76%); border: 1px solid rgba(34, 211, 238, 0.32); overflow: hidden; }
        .radar-ring { position: absolute; border: 1px dashed rgba(34, 211, 238, 0.14); border-radius: 50%; top: 50%; left: 50%; transform: translate(-50%, -50%); }
        .radar-ring.r1 { width: 46px; height: 46px; }
        .radar-ring.r2 { width: 94px; height: 94px; }
        .radar-ring.r3 { width: 136px; height: 136px; }
        .radar-cross-h { position: absolute; top: 50%; left: 0; right: 0; height: 1px; background: rgba(34,211,238,0.08); }
        .radar-cross-v { position: absolute; left: 50%; top: 0; bottom: 0; width: 1px; background: rgba(34,211,238,0.08); }
        .radar-sweep { position: absolute; inset: 0; border-radius: 50%; background: conic-gradient(from 0deg, rgba(34, 211, 238, 0.42) 0deg, rgba(168, 85, 247, 0.12) 55deg, transparent 105deg); animation: radarSpin 3.4s linear infinite; }
        @keyframes radarSpin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        .radar-blip { position: absolute; width: 7px; height: 7px; border-radius: 50%; transform: translate(-50%, -50%); }
        .blip-buy { background: var(--accent-emerald); box-shadow: 0 0 10px var(--accent-emerald); }
        .blip-scan { background: var(--accent-cyan); box-shadow: 0 0 8px var(--accent-cyan); }
        .blip-warn { background: var(--accent-amber); box-shadow: 0 0 8px var(--accent-amber); }
        .radar-meta-box { width: 100%; background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 6px; padding: 7px 9px; font-family: var(--font-mono); font-size: 0.6rem; color: var(--text-secondary); display: flex; flex-direction: column; gap: 3px; }
        .top24-panel-col { display: flex; flex-direction: column; gap: 6px; min-height: 252px; }
        .top24-list-wrap { display: flex; flex-direction: column; gap: 5px; max-height: 222px; overflow-y: auto; padding-right: 2px; }
        .top24-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 6px; flex-wrap: wrap; }
        .top24-row { display: grid; grid-template-columns: 92px 68px 1fr 72px; gap: 8px; align-items: center; padding: 6px 9px; border-radius: 6px; background: var(--bg-input); border: 1px solid var(--border-subtle); font-family: var(--font-mono); font-size: 0.64rem; cursor: pointer; }
        .top24-row:hover { border-color: var(--accent-cyan); background: var(--bg-elevated); }
        .top24-row.selected-pair { border-color: var(--accent-cyan); background: rgba(34, 211, 238, 0.08); }
        .vol-meter-track { width: 100%; height: 4px; background: rgba(148, 163, 184, 0.15); border-radius: 3px; overflow: hidden; margin-top: 3px; }
        .vol-meter-fill { height: 100%; background: linear-gradient(90deg, #10b981, var(--accent-cyan), var(--accent-violet)); border-radius: 3px; }
        .gainer-subname { font-size: 0.56rem; color: var(--text-muted); display: block; margin-top: 1px; }
        .section-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
        .section-title { font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-secondary); font-family: var(--font-mono); }
        .settings-panel { padding: 14px 16px; display: flex; flex-direction: column; gap: 12px; }
        .ai-readiness-box { background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 7px; padding: 10px 12px; display: flex; flex-direction: column; gap: 7px; }
        .ai-readiness-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; font-family: var(--font-mono); font-size: 0.68rem; }
        .quick-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
        .settings-group { background: var(--bg-input); border: 1px solid var(--border-subtle); border-radius: 7px; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px; }
        .settings-group-title { font-family: var(--font-mono); font-size: 0.66rem; font-weight: 700; color: var(--accent-cyan); text-transform: uppercase; letter-spacing: 0.05em; border-bottom: 1px solid var(--border-subtle); padding-bottom: 6px; }
        .setting-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.72rem; color: var(--text-secondary); }
        .setting-row label { flex: 1; cursor: pointer; }
        .setting-input, .setting-select { background: #070d1b; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); border-radius: 5px; padding: 4px 7px; font-size: 0.68rem; outline: none; text-align: right; }
        .setting-input { width: 74px; }
        .setting-select { width: 126px; text-align: left; }
        .setting-checkbox { width: 15px; height: 15px; accent-color: var(--accent-cyan); cursor: pointer; }
        .settings-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; border-top: 1px solid var(--border-subtle); padding-top: 11px; }
        .save-status { font-family: var(--font-mono); font-size: 0.68rem; color: var(--accent-emerald); font-weight: 600; }
        .table-card { overflow: hidden; }
        .table-scroll { max-height: 240px; overflow-y: auto; }
        table { width: 100%; border-collapse: collapse; text-align: left; font-family: var(--font-mono); font-size: 0.7rem; }
        th { color: var(--text-muted); font-weight: 600; padding: 9px 11px; border-bottom: 1px solid var(--border-subtle); font-size: 0.62rem; text-transform: uppercase; background: rgba(10, 17, 34, 0.96); position: sticky; top: 0; z-index: 2; }
        td { padding: 9px 11px; border-bottom: 1px solid rgba(56, 189, 248, 0.08); color: var(--text-primary); }
        tr:last-child td { border-bottom: none; }
        .filter-bar { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
        .filter-input { background: var(--bg-input); border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); border-radius: 5px; padding: 4px 9px; font-size: 0.68rem; outline: none; width: 130px; }
        .logs-box { padding: 11px 14px; height: 210px; max-height: 210px; overflow-y: auto; font-family: var(--font-mono); font-size: 0.69rem; color: var(--text-secondary); display: flex; flex-direction: column; gap: 5px; }
        .log-line { white-space: pre-wrap; word-break: break-all; line-height: 1.45; border-bottom: 1px dashed rgba(56, 189, 248, 0.08); padding-bottom: 4px; }
        .text-green { color: var(--accent-emerald); font-weight: 700; }
        .text-red { color: var(--accent-crimson); font-weight: 700; }
        .text-yellow { color: var(--accent-amber); font-weight: 700; }
        .text-cyan { color: var(--accent-cyan); font-weight: 700; }
        .modal-backdrop { position: fixed; inset: 0; background: rgba(2, 5, 13, 0.78); backdrop-filter: blur(5px); display: none; align-items: center; justify-content: center; z-index: 999; padding: 16px; }
        .modal-backdrop.open { display: flex; }
        .modal-card { background: #080f20; border: 1px solid var(--border-strong); border-radius: 9px; max-width: 420px; width: 100%; padding: 18px; display: flex; flex-direction: column; gap: 14px; }
        .modal-title { font-family: var(--font-mono); font-size: 0.82rem; font-weight: 700; color: var(--accent-cyan); }
        .modal-msg { font-size: 0.78rem; color: var(--text-secondary); line-height: 1.5; }
        .modal-actions { display: flex; justify-content: flex-end; gap: 8px; }
        .toast-container { position: fixed; right: 18px; bottom: 18px; display: flex; flex-direction: column; gap: 8px; z-index: 1000; }
        .toast { background: #091226; border: 1px solid var(--border-strong); color: var(--text-primary); font-family: var(--font-mono); font-size: 0.68rem; padding: 9px 13px; border-radius: 6px; max-width: 340px; }
        .toast.toast-ok { border-color: rgba(16, 185, 129, 0.6); color: var(--accent-emerald); }
        .toast.toast-err { border-color: rgba(244, 63, 94, 0.6); color: var(--accent-crimson); }
        @media (max-width: 1180px) { .quick-grid { grid-template-columns: repeat(2, 1fr); } .visual-desk-grid { grid-template-columns: 1fr; } }
        @media (max-width: 1000px) { .stats-grid { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 720px) { .quick-grid, .stats-grid, .vol-scanner-layout { grid-template-columns: 1fr; } body { padding: 10px; } }
    </style>
</head>
<body>
    <div class="container">
        <header class="quantum-panel desk-header">
            <div class="header-top">
                <div class="brand">
                    <div class="brand-title-row">
                        <span class="quantum-badge"><span class="quantum-badge-dot"></span>QUANTUM NEURAL GRID</span>
                        <h1>APEX MATRIX_SCALPER_v1_BOT + SAR &amp; AI</h1>
                    </div>
                    <div class="telemetry-strip">
                        <span class="telemetry-item" id="header-pair">Demo exekucia (Real avgPx Fill · Live OKX data · Bjorgum SAR)</span>
                        <span class="telemetry-item">Zostatok: <span id="header-balance" class="telemetry-val">-- USDC</span></span>
                        <span class="telemetry-item">Prioritny TF: <span id="header-tf" class="telemetry-val">{{ CURRENT_TIMEFRAME }}</span></span>
                        <span class="telemetry-item">BE / TTP / SL: <span id="header-ai" class="telemetry-val-cyan">+{{ SETTINGS.be_trigger_pct }}% | +{{ SETTINGS.tp_pct }}%/-{{ SETTINGS.ttp_trail_pct }}% | -{{ SETTINGS.fixed_sl_pct }}%</span></span>
                        <span class="telemetry-item">AI Presnosť (TG): <span id="header-ai-tg-acc" class="telemetry-val-cyan">0.0% (0/0)</span></span>
                        <span class="telemetry-item">Shadow SAR WR: <span id="header-shadow-wr" class="telemetry-val-cyan">0.0% (0W / 0L)</span></span>
                    </div>
                </div>

                <div class="header-actions">
                    <div class="custom-buy-box">
                        <input type="text" id="custom-coin" class="custom-buy-input" placeholder="SOL">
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
                    <button class="btn btn-reset-top" onclick="cleanResetLearning()">ÚPLNÝ RESET STRÁNKY</button>
                    <button id="sell-btn" class="btn btn-sell" onclick="sellNow()" disabled>SELL ALL</button>
                </div>
            </div>

            <div class="control-ribbon">
                <div class="ribbon-group">
                    <span class="ribbon-label">Timeframe</span>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '3M' %}btn-active-pill{% endif %}" data-tf="3m" onclick="setTf('3m')">3M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '5M' %}btn-active-pill{% endif %}" data-tf="5m" onclick="setTf('5m')">5M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '8M' %}btn-active-pill{% endif %}" data-tf="8m" onclick="setTf('8m')">8M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '10M' %}btn-active-pill{% endif %}" data-tf="10m" onclick="setTf('10m')">10M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '15M' %}btn-active-pill{% endif %}" data-tf="15m" onclick="setTf('15m')">15M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '20M' %}btn-active-pill{% endif %}" data-tf="20m" onclick="setTf('20m')">20M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '30M' %}btn-active-pill{% endif %}" data-tf="30m" onclick="setTf('30m')">30M ★</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '45M' %}btn-active-pill{% endif %}" data-tf="45m" onclick="setTf('45m')">45M</button>
                    <button class="tf-btn btn btn-mini {% if CURRENT_TIMEFRAME|upper == '1H' %}btn-active-pill{% endif %}" data-tf="1h" onclick="setTf('1h')">1H</button>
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
                        <span>AI Poradca &amp; Pamäť obchodov (Bez blokovania)</span>
                        <span class="live-pill">OBSERVE &amp; ADVISE</span>
                        <span class="violet-pill" id="ai-card-tf-pill">{{ CURRENT_TIMEFRAME }}</span>
                    </div>
                    <div class="ribbon-group">
                        <button class="btn btn-mini btn-on" onclick="manualScanGainers()">SKENOVAT TOP GAINERS</button>
                    </div>
                </div>

                <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:2px;">
                    <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:9px 10px;">
                        <div class="stat-label" style="font-size:0.58rem;">AI Naučené vzorky</div>
                        <div class="stat-value" style="font-size:1.05rem;margin-top:3px;" id="ai-card-learned-total">0</div>
                        <div class="stat-sub" style="font-size:0.58rem;" id="ai-card-learned-wl">0W / 0L (WR 0.0%)</div>
                    </div>
                    <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:9px 10px;">
                        <div class="stat-label" style="font-size:0.58rem;">Presnosť AI Telegram tipov</div>
                        <div class="stat-value text-cyan" style="font-size:1.05rem;margin-top:3px;" id="ai-card-tg-acc">0.0%</div>
                        <div class="stat-sub" style="font-size:0.58rem;" id="ai-card-tg-hits">0 správnych z 0 tipov</div>
                    </div>
                    <div style="background:var(--bg-input);border:1px solid var(--border-subtle);border-radius:7px;padding:9px 10px;">
                        <div class="stat-label" style="font-size:0.58rem;">Shadow SAR Simulátor</div>
                        <div class="stat-value" style="font-size:1.05rem;margin-top:3px;" id="ai-card-shadow-wr">0.0%</div>
                        <div class="stat-sub" style="font-size:0.58rem;" id="ai-card-shadow-pnl">0 obchodov · +0.00 $</div>
                    </div>
                </div>

                <div style="background:var(--bg-input);border:1px solid rgba(34,211,238,0.28);border-radius:7px;padding:10px 12px;display:flex;flex-direction:column;gap:6px;">
                    <div style="font-family:var(--font-mono);font-size:0.65rem;font-weight:700;color:var(--accent-cyan);">
                        ŽIVÉ AI ODPORÚČANIA Z TOP 20 TOKENOV V TEJTO MINÚTE:
                    </div>
                    <div id="ai-top3-advice-box" style="display:flex;flex-direction:column;gap:4px;font-family:var(--font-mono);font-size:0.64rem;color:var(--text-primary);">
                        <div>1. Analyzujem Top 20 tokenov na {{ CURRENT_TIMEFRAME }} grafe...</div>
                    </div>
                </div>

                <div class="chart-legend" style="margin-top:auto;">
                    <div class="legend-items">
                        <span><i class="legend-dot" style="background:#22d3ee;"></i>Skorý BE +0.5% -> TTP +1.3%</span>
                        <span><i class="legend-dot" style="background:#10b981;"></i>Real OKX Fill Price (avgPx)</span>
                    </div>
                    <span id="ai-card-file-lbl" class="text-cyan">ai_trade_memory.json</span>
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
                            <div class="radar-blip blip-buy" style="top: 24%; left: 68%;"></div>
                            <div class="radar-blip blip-buy" style="top: 58%; left: 32%;"></div>
                            <div class="radar-blip blip-scan" style="top: 38%; left: 26%;"></div>
                            <div class="radar-blip blip-warn" style="top: 72%; left: 70%;"></div>
                        </div>
                        <div class="radar-meta-box">
                            <span>Aktivny par: <b class="text-cyan" id="radar-active-pair">SOL/USDC</b></span>
                            <span>24h Rast: <b class="text-green" id="radar-active-chg">+0.00%</b></span>
                            <span>24h Objem: <b class="text-yellow" id="radar-active-vol">$0</b></span>
                        </div>
                    </div>

                    <div class="top24-panel-col">
                        <div id="top5m-pick-banner" style="padding:7px 9px;border-radius:6px;background:rgba(34,211,238,0.08);border:1px solid rgba(34,211,238,0.35);font-family:var(--font-mono);font-size:0.63rem;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                            <div>
                                <b class="text-cyan" id="top5m-pick-headline">SAR PORADCA: Vyhodnocujem USDC Top Gainerov...</b>
                                <div style="color:var(--text-secondary);font-size:0.59rem;margin-top:2px;" id="top5m-pick-reason">Hladam potvrdeny obrat Parabolic SAR na modry pri modrej T3 Fast.</div>
                            </div>
                            <button class="btn btn-mini btn-on" id="top5m-focus-btn" style="display:none;" onclick="focusTop5mPick()">VYBRAT TOP 1</button>
                        </div>
                        <div class="top24-toolbar">
                            <span class="update-tag" id="top24-count-lbl">Spot Top Gainers · USDC par (zoradene podla 24h %)</span>
                            <button class="btn btn-mini" onclick="refreshOkxTop24Volume(true)">OBNOVIT 24H</button>
                        </div>
                        <div class="top24-list-wrap" id="top24-volume-list">
                            <div class="top24-row">
                                <b>SOL/USDC</b>
                                <span class="text-green">--</span>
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
                <span class="section-title">Nastavenia Bjorgum SAR (30M Natívny OKX · 2-stupňová ochrana zisku · Real Fill Price)</span>
                <span id="pine-active-badge" class="text-yellow mono" style="font-size: 0.68rem;">BE: +{{ SETTINGS.be_trigger_pct }}% (na nulu) | TTP: +{{ SETTINGS.tp_pct }}% / -{{ SETTINGS.ttp_trail_pct }}% | SL: -{{ SETTINGS.fixed_sl_pct }}%</span>
            </div>
            <div class="quantum-panel settings-panel">
                <div class="ai-readiness-box">
                    <div class="ai-readiness-top">
                        <span id="ai-learned-summary" class="text-yellow">Logika: 1. stupeň Skorý Break-Even pri +0.50% (posunie na nákup + poplatky) -> 2. stupeň Trailing TP pri +1.30% (-0.35% odstup) -> Havarijný SL -1.50%</span>
                        <button class="btn btn-mini btn-on" onclick="manualScanGainers()">OBNOVIT SAR SKENER</button>
                    </div>
                    <div class="progress-track">
                        <div id="ai-readiness-bar" class="progress-fill"></div>
                    </div>
                    <div class="ai-readiness-top" style="font-size: 0.64rem; color: var(--text-secondary);">
                        <span id="shadow-sim-summary">Shadow SAR simulator: nacitavam...</span>
                    </div>
                </div>

                <div class="quick-grid">
                    <div class="settings-group">
                        <div class="settings-group-title">1. SAR Vstup, Potvrdenie &amp; T3 Filter</div>
                        <div class="setting-row">
                            <label for="sar-only-confirmed">Len uzavreté sviečky (SAR/T3)</label>
                            <input type="checkbox" id="sar-only-confirmed" class="setting-checkbox" {% if SETTINGS.only_confirmed %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-early-enabled">Skorší nákup pred SAR</label>
                            <input type="checkbox" id="sar-early-enabled" class="setting-checkbox" {% if SETTINGS.early_entry_enabled %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-early-dist">Odstup pre skorší vstup (%)</label>
                            <input type="number" id="sar-early-dist" class="setting-input" min="0.01" max="2.0" step="0.01" value="{{ SETTINGS.early_entry_dist_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-whipsaw-sec">Zámok po nákupe (sek.)</label>
                            <input type="number" id="sar-whipsaw-sec" class="setting-input" min="0" max="1800" step="10" value="{{ SETTINGS.anti_whipsaw_sec }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-t3-len">Perióda T3 Fast</label>
                            <input type="number" id="sar-t3-len" class="setting-input" min="1" max="100" step="1" value="{{ SETTINGS.t3_len }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-t3-vfactor">Faktor T3 Fast</label>
                            <input type="number" id="sar-t3-vfactor" class="setting-input" min="0.0" max="1.0" step="0.05" value="{{ SETTINGS.t3_vfactor }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-start">SAR Start / Inc</label>
                            <input type="number" id="sar-start" class="setting-input" min="0.001" max="0.5" step="0.001" value="{{ SETTINGS.sar_start }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-max">SAR Maximum</label>
                            <input type="number" id="sar-max" class="setting-input" min="0.01" max="1.0" step="0.01" value="{{ SETTINGS.sar_max }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-strict-cycle">Cyklus BUY -&gt; SELL -&gt; BUY</label>
                            <input type="checkbox" id="sar-strict-cycle" class="setting-checkbox" {% if SETTINGS.strict_buy_sell_cycle %}checked{% endif %}>
                        </div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">2. Cieľ TP (1.3%) a Trailing TP</div>
                        <div class="setting-row">
                            <label for="sar-tp-pct">Cieľ TP aktivácia (%)</label>
                            <input type="number" id="sar-tp-pct" class="setting-input" min="0.05" max="500.0" step="0.05" value="{{ SETTINGS.tp_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-use-ttp">Trailing TP (TTP) zapnutý</label>
                            <input type="checkbox" id="sar-use-ttp" class="setting-checkbox" {% if SETTINGS.use_ttp %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-ttp-trail">Odstup TTP z maxima (%)</label>
                            <input type="number" id="sar-ttp-trail" class="setting-input" min="0.01" max="50.0" step="0.01" value="{{ SETTINGS.ttp_trail_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-use-fixed-sl">Havarijný SL zapnutý</label>
                            <input type="checkbox" id="sar-use-fixed-sl" class="setting-checkbox" {% if SETTINGS.use_fixed_sl %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-fixed-sl-pct">Havarijný Stop-Loss (%)</label>
                            <input type="number" id="sar-fixed-sl-pct" class="setting-input" min="0.1" max="50.0" step="0.05" value="{{ SETTINGS.fixed_sl_pct }}">
                        </div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">3. Skorý Break-Even (na nulu)</div>
                        <div class="setting-row">
                            <label for="sar-use-be">Skorý Break-Even zapnutý</label>
                            <input type="checkbox" id="sar-use-be" class="setting-checkbox" {% if SETTINGS.use_breakeven %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-be-trigger">Zisk % pre posun na nulu</label>
                            <input type="number" id="sar-be-trigger" class="setting-input" min="0.05" max="50.0" step="0.05" value="{{ SETTINGS.be_trigger_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-use-trailing">Klasický Trailing Stop</label>
                            <input type="checkbox" id="sar-use-trailing" class="setting-checkbox" {% if SETTINGS.use_trailing %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-trail-pct">Vzdialenosť TS (%)</label>
                            <input type="number" id="sar-trail-pct" class="setting-input" min="0.1" max="50.0" step="0.1" value="{{ SETTINGS.trail_pct }}">
                        </div>
                    </div>

                    <div class="settings-group">
                        <div class="settings-group-title">4. AI Telegram Poradca &amp; Poplatky</div>
                        <div class="setting-row">
                            <label for="sar-ai-tg">AI tipy na Telegram</label>
                            <input type="checkbox" id="sar-ai-tg" class="setting-checkbox" {% if SETTINGS.ai_tg_notify %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-ai-min-prob">Min. zhoda pre TG tip (%)</label>
                            <input type="number" id="sar-ai-min-prob" class="setting-input" min="40" max="95" step="1" value="{{ SETTINGS.ai_tg_min_prob }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-sim-fees">Simulovať OKX poplatky</label>
                            <input type="checkbox" id="sar-sim-fees" class="setting-checkbox" {% if SETTINGS.simulate_fees %}checked{% endif %}>
                        </div>
                        <div class="setting-row">
                            <label for="sar-taker-fee">Poplatok za 1 stranu (%)</label>
                            <input type="number" id="sar-taker-fee" class="setting-input" min="0.00" max="2.00" step="0.01" value="{{ SETTINGS.taker_fee_pct }}">
                        </div>
                        <div class="setting-row">
                            <label for="sar-shadow-enabled">Imaginárny SAR simulátor</label>
                            <input type="checkbox" id="sar-shadow-enabled" class="setting-checkbox" {% if SETTINGS.shadow_sim_enabled %}checked{% endif %}>
                        </div>
                    </div>
                </div>

                <div class="settings-footer">
                    <span id="pine-save-status" class="save-status">Pripravene (30M Nativny OKX · BE +0.5% -> TTP +1.3%/-0.35% -> SL -1.5%).</span>
                    <div class="ribbon-group">
                        <button class="btn btn-mini btn-reset-top" onclick="cleanResetLearning()">ÚPLNÝ RESET STRÁNKY (OD ZAČIATKU)</button>
                        <button class="btn btn-on" onclick="saveStrategySettings()">ULOZIT NASTAVENIA</button>
                    </div>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Imaginárne („Shadow“) SAR obchody (trénujú AI pamäť)</span>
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
                                <th>Vstup -&gt; Vystup</th>
                                <th>Dovod vystupu</th>
                                <th>Cisty PnL</th>
                            </tr>
                        </thead>
                        <tbody id="shadow-trades-body">
                            <tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete imaginarne SAR obchody.</td></tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </section>

        <section>
            <div class="section-header">
                <span class="section-title">Aktivne pozicie (Skutočný Fill avgPx)</span>
                <span id="active-positions-count" class="text-cyan mono" style="font-size: 0.68rem;">0 / {{ SETTINGS.max_parallel }}</span>
            </div>
            <div class="quantum-panel table-card">
                <div class="table-scroll">
                    <table>
                        <thead>
                            <tr>
                                <th>Par</th>
                                <th>Vstup (Fill)</th>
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
                <span class="section-title">Trhovy skener (zive SAR + T3 data &amp; AI skore)</span>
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
                                <th>SAR Odstup</th>
                                <th>Stav SAR &amp; T3</th>
                                <th>AI Odhad</th>
                                <th>Pozicia</th>
                                <th>Break-Even</th>
                                <th>Trailing TP</th>
                                <th>Stop / Exit</th>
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
                                <th>Dovod</th>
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
                    <a href="/api/download-logs-24h?fmt=log" download class="btn btn-mini" style="text-decoration:none;">STIAHNUŤ 24H LOGY (.LOG)</a>
                    <a href="/api/download-logs-24h?fmt=json" download class="btn btn-mini" style="text-decoration:none;">24H (.JSON)</a>
                    <button type="button" class="btn btn-mini" id="regime-filter-btn" onclick="toggleRegimeFilter()">BEAR/SIDEWAYS: ON</button>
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
            "initialSymbols": {{ TOP_LIQUID_SYMBOLS|tojson }}
        }
    </script>

    <script>
        const INITIAL_DATA = JSON.parse(document.getElementById("apex-initial-data").textContent || "{}");
        let isBotActive = Boolean(INITIAL_DATA.isBotActive);
        let currentTf = INITIAL_DATA.currentTf || "30M";
        let maxParallel = Number(INITIAL_DATA.maxParallel || 4);
        let maxBudgetCap = Number(INITIAL_DATA.maxBudgetCap || 1000);
        let compoundingEnabled = Boolean(INITIAL_DATA.compoundingEnabled);
        let useBtcFilter = Boolean(INITIAL_DATA.useBtcFilter);
        let availableSymbols = Array.isArray(INITIAL_DATA.initialSymbols) && INITIAL_DATA.initialSymbols.length ? INITIAL_DATA.initialSymbols : ["SOL-USDC", "SUI-USDC", "DOGE-USDC"];

        let latestScannerData = {};
        let latestActiveTrades = {};
        let scannerFilter = "ALL";
        let logFilter = "ALL";
        let latestLogEntries = [];
        let selectedChartCoin = (availableSymbols[0] || "SOL-USDC").split("-")[0];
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

        function selectChartCoin(coin) {
            selectedChartCoin = String(coin || "SOL").toUpperCase();
            const match = top24GainersCache.find((x) => x.coin === selectedChartCoin);
            if (match) updateRadarMeta(match);
            renderTop24GainersList();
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

        function computeBestSarPick(list) {
            if (!Array.isArray(list) || !list.length) return null;
            let best = null;
            for (const item of list) {
                const sc = latestScannerData[item.coin] || {};
                const chg = Number(item.chg24h || 0);
                const volM = Number(item.volUsd24h || 0) / 1e6;
                const isSarBull = String(sc.sar_state || "").includes("MODRY") || sc.signal === "BUY";
                const overheated = chg > 45.0;
                let score = Math.min(25, Math.max(0, chg)) * 1.4 + Math.min(25, Math.log10(Math.max(1, volM)) * 10);
                if (isSarBull) score += 22;
                if (sc.signal === "BUY") score += 18;
                if (overheated) score -= 18;
                const reasons = [];
                reasons.push("24h " + (chg >= 0 ? "+" : "") + chg.toFixed(1) + "%");
                reasons.push("objem " + formatCompactUsd(item.volUsd24h));
                if (sc.signal === "BUY") reasons.push("MODRY SAR + T3");
                else if (isSarBull) reasons.push("Modry SAR trend");
                if (overheated) reasons.push("pozor na prehriatie");
                if (!best || score > best.score) best = { item, score, reason: reasons.join(" · ") };
            }
            return best;
        }

        function focusTop5mPick() {
            if (!top5mPickSymbol) return;
            selectChartCoin(top5mPickSymbol);
            showToast("Vybrany SAR favorit: " + top5mPickSymbol + "/USDC", "ok");
        }

        function renderTop24GainersList() {
            const wrap = document.getElementById("top24-volume-list");
            if (!wrap) return;
            const pick = computeBestSarPick(top24GainersCache);
            const headlineEl = document.getElementById("top5m-pick-headline");
            const reasonEl = document.getElementById("top5m-pick-reason");
            const focusBtn = document.getElementById("top5m-focus-btn");
            if (pick && headlineEl && reasonEl) {
                top5mPickSymbol = pick.item.coin;
                headlineEl.textContent = "SAR PORADCA: " + pick.item.pair + " (" + (pick.item.chg24h >= 0 ? "+" : "") + pick.item.chg24h.toFixed(2) + "%)";
                reasonEl.textContent = pick.reason;
                if (focusBtn) {
                    focusBtn.style.display = "inline-flex";
                    focusBtn.textContent = "VYBRAT " + pick.item.coin;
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
                parsed.push({ coin, pair: coin + "/USDC", last, chg24h, volUsd24h: volCcy24h });
            }
            parsed.sort((a, b) => b.chg24h - a.chg24h);
            top24GainersCache = parsed.slice(0, 12);
            const tagEl = document.getElementById("top24-updated-tag");
            if (tagEl) tagEl.textContent = "Sync " + new Date().toLocaleTimeString("sk-SK");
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
                    "Shadow SAR simulator (" + (shadowInfo.enabled ? "ZAPNUTY" : "VYPNUTY") +
                    ") · WR: " + wrTxt +
                    " · Otvorene: " + Number(shadowInfo.open_count || 0) +
                    " · Cisty PnL: " + (Number(shadowInfo.net_pnl || 0) >= 0 ? "+" : "") + Number(shadowInfo.net_pnl || 0).toFixed(2) + " $";
            }
            if (!body) return;
            const trades = Array.isArray(shadowInfo.recent_trades) ? shadowInfo.recent_trades : [];
            if (!trades.length) {
                body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">Ziadne uzavrete imaginarne SAR obchody.</td></tr>';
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
                        "<td>" + (t.mode || "SAR_RED_DOT") + "</td>" +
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
                if (scannerFilter === "BUY") return info.signal === "BUY" || String(info.exec_signal || "").includes("BUY");
                if (scannerFilter === "POS") return inPos;
                return true;
            });
            if (!entries.length) {
                body.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne pary zodpovedajuce filtru.</td></tr>';
                return;
            }
            body.innerHTML = entries.map(([coin, info]) => {
                const sig = info.signal || "WAIT";
                const sigCls = sig === "BUY" ? "text-green" : (sig === "SELL" || sig === "T3_RED_BLOCK" ? "text-red" : (sig === "HOLD" ? "text-cyan" : "text-yellow"));
                return (
                    "<tr>" +
                        "<td><b>" + info.symbol + "</b></td>" +
                        "<td>" + formatPriceSmart(info.price) + "</td>" +
                        "<td>" + Number(info.oscillator || 0).toFixed(2) + "%</td>" +
                        "<td>" + (info.impulse || info.sar_state || "--") + "</td>" +
                        "<td class='text-cyan'>" + (info.ai_score || "--") + "</td>" +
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
                if (js.settings) syncInputsFromSettings(js.settings);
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
            if (!coin) { showToast("Zadajte ticker coinu (napr. SOL, SUI).", "err"); return; }
            const js = await postAction("/api/manual-buy/" + encodeURIComponent(coin));
            if (js && js.status === "success") { if (inp) inp.value = ""; showToast("Manualny nakup odoslany: " + js.symbol, "ok"); }
        }
        async function sellSingleCoin(coin) {
            await postAction("/api/sell-coin/" + encodeURIComponent(coin), "Rucny predaj", "Zatvorit poziciu " + coin + "-USDC?");
        }
        async function sellNow() {
            await postAction("/api/sell-now", "Zatvorit vsetky pozicie", "Naozaj chcete okamzite predat vsetky otvorene pozicie?");
        }
        async function manualScanGainers() {
            const js = await postAction("/api/scan-top-gainers");
            if (js && js.status === "success") showToast("SAR Top Gainers skener aktualizovany.", "ok");
        }
        async function cleanResetLearning() {
            const js = await postAction(
                "/api/clean-reset-learning",
                "ÚPLNÝ RESET APEX STRÁNKY",
                "Naozaj chcete vymazať celú históriu obchodov, Shadow obchody, AI pamäť a nastaviť 30M TF (BE +0.5% / TTP +1.3% / SL -1.5%)?"
            );
            if (js && js.status === "success") {
                await refreshStatus();
                showToast("APEX stránka bola kompletne vyresetovaná na 30M preset!", "ok");
            }
        }
        async function clearSystemLogs() {
            const js = await postAction("/api/clear-logs");
            if (js && js.status === "success") showToast("Logy precistene.", "ok");
        }
        async function toggleRegimeFilter() {
            const js = await postAction("/api/toggle-regime-filter");
            if (js && js.status === "success") showToast("Filter BEAR/SIDEWAYS: " + (js.block_bear_sideways_buys ? "ZAPNUTY" : "VYPNUTY"), "ok");
        }

        function syncInputsFromSettings(s) {
            if (!s) return;
            const setVal = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined) el.value = v; };
            const setChk = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined) el.checked = Boolean(v); };
            setChk("sar-only-confirmed", s.only_confirmed);
            setChk("sar-early-enabled", s.early_entry_enabled);
            setVal("sar-early-dist", s.early_entry_dist_pct);
            setVal("sar-whipsaw-sec", s.anti_whipsaw_sec);
            setVal("sar-t3-len", s.t3_len);
            setVal("sar-t3-vfactor", s.t3_vfactor);
            setVal("sar-start", s.sar_start);
            setVal("sar-max", s.sar_max);
            setChk("sar-strict-cycle", s.strict_buy_sell_cycle);
            setVal("sar-tp-pct", s.tp_pct);
            setChk("sar-use-ttp", s.use_ttp);
            setVal("sar-ttp-trail", s.ttp_trail_pct);
            setChk("sar-use-fixed-sl", s.use_fixed_sl);
            setVal("sar-fixed-sl-pct", s.fixed_sl_pct);
            setChk("sar-use-be", s.use_breakeven);
            setVal("sar-be-trigger", s.be_trigger_pct);
            setChk("sar-use-trailing", s.use_trailing);
            setVal("sar-trail-pct", s.trail_pct);
            setChk("sar-ai-tg", s.ai_tg_notify);
            setVal("sar-ai-min-prob", s.ai_tg_min_prob);
            setChk("sar-sim-fees", s.simulate_fees);
            setVal("sar-taker-fee", s.taker_fee_pct);
            setChk("sar-shadow-enabled", s.shadow_sim_enabled);
        }

        async function saveStrategySettings() {
            const sarStartVal = parseFloat(document.getElementById("sar-start")?.value || "0.043");
            const payload = {
                only_confirmed: Boolean(document.getElementById("sar-only-confirmed")?.checked),
                early_entry_enabled: Boolean(document.getElementById("sar-early-enabled")?.checked),
                early_entry_dist_pct: parseFloat(document.getElementById("sar-early-dist")?.value || "0.15"),
                anti_whipsaw_sec: parseInt(document.getElementById("sar-whipsaw-sec")?.value || "600", 10),
                t3_len: parseInt(document.getElementById("sar-t3-len")?.value || "8", 10),
                t3_vfactor: parseFloat(document.getElementById("sar-t3-vfactor")?.value || "0.7"),
                sar_start: sarStartVal,
                sar_inc: sarStartVal,
                sar_max: parseFloat(document.getElementById("sar-max")?.value || "0.340"),
                strict_buy_sell_cycle: Boolean(document.getElementById("sar-strict-cycle")?.checked),
                tp_pct: parseFloat(document.getElementById("sar-tp-pct")?.value || "1.30"),
                use_ttp: Boolean(document.getElementById("sar-use-ttp")?.checked),
                ttp_trail_pct: parseFloat(document.getElementById("sar-ttp-trail")?.value || "0.35"),
                use_fixed_sl: Boolean(document.getElementById("sar-use-fixed-sl")?.checked),
                fixed_sl_pct: parseFloat(document.getElementById("sar-fixed-sl-pct")?.value || "1.50"),
                use_breakeven: Boolean(document.getElementById("sar-use-be")?.checked),
                be_trigger_pct: parseFloat(document.getElementById("sar-be-trigger")?.value || "0.50"),
                use_trailing: Boolean(document.getElementById("sar-use-trailing")?.checked),
                trail_pct: parseFloat(document.getElementById("sar-trail-pct")?.value || "1.50"),
                ai_tg_notify: Boolean(document.getElementById("sar-ai-tg")?.checked),
                ai_tg_min_prob: parseFloat(document.getElementById("sar-ai-min-prob")?.value || "62"),
                simulate_fees: Boolean(document.getElementById("sar-sim-fees")?.checked),
                taker_fee_pct: parseFloat(document.getElementById("sar-taker-fee")?.value || "0.05"),
                shadow_sim_enabled: Boolean(document.getElementById("sar-shadow-enabled")?.checked),
            };
            try {
                const res = await fetch("/api/update-strategy-settings", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const js = await res.json();
                if (js.status === "success") {
                    const st = document.getElementById("pine-save-status");
                    if (st) st.textContent = "Nastavenia ulozene o " + new Date().toLocaleTimeString("sk-SK");
                    showToast("Nastavenia SAR + AI ulozene.", "ok");
                    await refreshStatus();
                } else {
                    showToast(js.message || "Chyba pri ukladani.", "err");
                }
            } catch (e) {
                showToast("Chyba siete: " + e, "err");
            }
        }

        function renderActiveTrades(tradesMap) {
            const body = document.getElementById("active-trades-body");
            const sellBtn = document.getElementById("sell-btn");
            const cntLbl = document.getElementById("active-positions-count");
            const coins = Object.keys(tradesMap || {});
            if (cntLbl) cntLbl.textContent = coins.length + " / " + maxParallel;
            if (sellBtn) sellBtn.disabled = coins.length === 0;
            if (!body) return;
            if (!coins.length) {
                body.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne otvorene pozicie.</td></tr>';
                return;
            }
            body.innerHTML = coins.map((coin) => {
                const t = tradesMap[coin];
                const netP = Number(t.live_pnl_pct || 0);
                const netU = Number(t.live_pnl_usdc || 0);
                const grP = Number(t.gross_pnl_pct || 0);
                const grU = Number(t.gross_pnl_usdc || 0);
                const feeU = Number(t.est_total_fee_usdc || 0);
                const netCls = netU >= 0 ? "text-green" : "text-red";
                const grCls = grU >= 0 ? "text-green" : "text-red";
                const prot = [];
                if (t.be_active) prot.push("BE AKTIVNY (0.00%)");
                if (t.ttp_active && t.ttp_stop_price) prot.push("TTP " + formatPriceSmart(t.ttp_stop_price));
                if (t.fixed_sl_price) prot.push("SL " + formatPriceSmart(t.fixed_sl_price));
                if (!prot.length) prot.push("SAR Exit");
                return (
                    "<tr>" +
                        "<td><b>" + t.market_pair + "</b></td>" +
                        "<td>" + formatPriceSmart(t.entry_price) + "</td>" +
                        "<td>" + formatPriceSmart(t.current_price) + "</td>" +
                        "<td>" + Number(t.amount || 0).toFixed(4) + "</td>" +
                        "<td>" + Number(t.invested_usdc || 0).toFixed(2) + "</td>" +
                        "<td>-" + feeU.toFixed(3) + " $</td>" +
                        "<td class='" + netCls + "'>" + (netU >= 0 ? "+" : "") + netP.toFixed(2) + "% (" + (netU >= 0 ? "+" : "") + netU.toFixed(2) + " $)</td>" +
                        "<td class='" + grCls + "'>" + (grU >= 0 ? "+" : "") + grP.toFixed(2) + "% (" + (grU >= 0 ? "+" : "") + grU.toFixed(2) + " $)</td>" +
                        "<td class='text-cyan'>" + prot.join(" | ") + "</td>" +
                        "<td><button class='btn btn-mini btn-sell' onclick=\"sellSingleCoin('" + coin + "')\">SELL</button></td>" +
                    "</tr>"
                );
            }).join("");
        }

        function renderHistoryTable(histList) {
            const body = document.getElementById("history-body");
            if (!body) return;
            if (!Array.isArray(histList) || !histList.length) {
                body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:18px;">Ziadne uzavrete obchody.</td></tr>';
                return;
            }
            body.innerHTML = histList.slice(0, 60).map((h) => {
                const netU = Number(h.pnl_usdc || 0);
                const netP = Number(h.pnl_pct || 0);
                const grU = Number(h.gross_pnl_usdc !== undefined ? h.gross_pnl_usdc : netU);
                const grP = Number(h.gross_pnl_pct !== undefined ? h.gross_pnl_pct : netP);
                const feeU = Number(h.fee_usdc || 0);
                const cls = netU >= 0 ? "text-green" : "text-red";
                return (
                    "<tr>" +
                        "<td>" + (h.time || "--") + "</td>" +
                        "<td><b>" + (h.result_badge || "") + " " + (h.symbol || "--") + "</b></td>" +
                        "<td>" + (h.reason || "--") + "</td>" +
                        "<td class='" + cls + "'>" + (netU >= 0 ? "+" : "") + netP.toFixed(2) + "% (" + (netU >= 0 ? "+" : "") + netU.toFixed(2) + " $)</td>" +
                        "<td>" + (grU >= 0 ? "+" : "") + grP.toFixed(2) + "% (" + (grU >= 0 ? "+" : "") + grU.toFixed(2) + " $)</td>" +
                        "<td>-" + feeU.toFixed(3) + " $</td>" +
                    "</tr>"
                );
            }).join("");
        }

        function renderAiAdvisorCard(aiInfo) {
            if (!aiInfo) return;
            const totEl = document.getElementById("ai-card-learned-total");
            const wlEl = document.getElementById("ai-card-learned-wl");
            const tgAccEl = document.getElementById("ai-card-tg-acc");
            const tgHitsEl = document.getElementById("ai-card-tg-hits");
            const hdrTgAcc = document.getElementById("header-ai-tg-acc");
            const top3Box = document.getElementById("ai-top3-advice-box");
            const tfPill = document.getElementById("ai-card-tf-pill");

            if (tfPill) tfPill.textContent = currentTf;
            if (totEl) totEl.textContent = String(aiInfo.total_learned || 0);
            if (wlEl) wlEl.textContent = (aiInfo.wins || 0) + "W / " + (aiInfo.losses || 0) + "L (WR " + Number(aiInfo.win_rate || 0).toFixed(1) + "%)";

            const accStr = Number(aiInfo.tg_accuracy_pct || 0).toFixed(1) + "%";
            const hitsStr = (aiInfo.tg_hits || 0) + "/" + (aiInfo.tg_total || 0);
            if (tgAccEl) tgAccEl.textContent = accStr;
            if (tgHitsEl) tgHitsEl.textContent = (aiInfo.tg_hits || 0) + " správnych z " + (aiInfo.tg_total || 0) + " tipov";
            if (hdrTgAcc) hdrTgAcc.textContent = accStr + " (" + hitsStr + ")";

            if (top3Box) {
                const top3 = Array.isArray(aiInfo.top3_advice) ? aiInfo.top3_advice : [];
                if (!top3.length) {
                    top3Box.innerHTML = "<div>1. Čakám na prvé dáta zo skenera (" + currentTf + ")...</div>";
                } else {
                    top3Box.innerHTML = top3.map((item, idx) => {
                        const isBuy = item.signal === "BUY";
                        const badgeCls = isBuy ? "text-green" : "text-cyan";
                        const statusTxt = isBuy ? "ODPORÚČAM NÁKUP (BUY)" : (item.exec_signal || "SLEDUJEM");
                        return (
                            "<div>" +
                                "<b>" + (idx + 1) + ". " + item.symbol + "</b> · " +
                                "<span class='" + badgeCls + "'>AI zhoda: " + Number(item.ai_prob || 0).toFixed(1) + "% (" + statusTxt + ")</span>" +
                                " <span style='color:var(--text-secondary);'>— " + (item.ai_reason || "") + "</span>" +
                            "</div>"
                        );
                    }).join("");
                }
            }
        }

        async function refreshStatus() {
            try {
                const res = await fetch("/api/status", { cache: "no-store" });
                const data = await res.json();

                isBotActive = Boolean(data.is_bot_active);
                currentTf = data.tf || currentTf;
                maxParallel = Number(data.max_parallel || maxParallel);
                maxBudgetCap = Number(data.max_budget_cap || maxBudgetCap);
                compoundingEnabled = Boolean(data.compounding_enabled);
                useBtcFilter = Boolean(data.use_btc_filter);
                if (Array.isArray(data.symbols) && data.symbols.length) availableSymbols = data.symbols;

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
                    compBtn.className = "btn" + (compoundingEnabled ? " btn-active-pill" : "");
                }

                document.querySelectorAll(".tf-btn").forEach((b) => b.classList.toggle("btn-active-pill", (b.dataset.tf || "").toUpperCase() === currentTf.toUpperCase()));
                document.querySelectorAll(".parallel-btn").forEach((b) => b.classList.toggle("btn-active-pill", Number(b.dataset.val) === maxParallel));
                document.querySelectorAll(".budget-btn").forEach((b) => b.classList.toggle("btn-active-pill", Number(b.dataset.val) === Math.round(maxBudgetCap)));

                const balEl = document.getElementById("header-balance");
                if (balEl) balEl.textContent = Number(data.balance || 0).toFixed(2) + " " + (data.balance_ccy || "USDC");
                const tfEl = document.getElementById("header-tf");
                if (tfEl) tfEl.textContent = currentTf;
                const stEl = document.getElementById("current-stage");
                if (stEl && data.stage) stEl.textContent = data.stage;
                const updEl = document.getElementById("last-update-tag");
                if (updEl) updEl.textContent = "Aktualizacia: " + new Date().toLocaleTimeString("sk-SK");

                const regBadge = document.getElementById("market-regime-badge");
                if (regBadge) {
                    const reg = String(data.market_regime || "BULL").toUpperCase();
                    if (reg === "SIDEWAYS") { regBadge.textContent = "BOCNY TRH"; regBadge.className = "regime-badge regime-sideways"; }
                    else if (reg === "BEAR") { regBadge.textContent = "MEDVEDI TRH"; regBadge.className = "regime-badge regime-bear"; }
                    else { regBadge.textContent = "BYCI TRH"; regBadge.className = "regime-badge regime-bull"; }
                }

                const regBtn = document.getElementById("regime-filter-btn");
                if (regBtn) {
                    const blk = Boolean(data.block_bear_sideways_buys);
                    regBtn.textContent = "BEAR/SIDEWAYS: " + (blk ? "ON" : "OFF");
                    regBtn.className = "btn btn-mini " + (blk ? "btn-on" : "btn-off");
                }

                if (data.stats) {
                    document.getElementById("stat-winrate").textContent = Number(data.stats.win_rate || 0).toFixed(1) + "%";
                    document.getElementById("stat-trades").textContent = String(data.stats.total_trades || 0);
                    document.getElementById("stat-winloss").textContent = (data.stats.wins || 0) + "W / " + (data.stats.losses || 0) + "L";
                    const netPnl = Number(data.stats.total_pnl || 0);
                    const pnlEl = document.getElementById("stat-pnl");
                    pnlEl.textContent = (netPnl >= 0 ? "+" : "") + netPnl.toFixed(2) + " $";
                    pnlEl.className = "stat-value " + (netPnl >= 0 ? "text-green" : "text-red");
                    const grPnl = Number(data.stats.gross_pnl || 0);
                    const fees = Number(data.stats.total_fees || 0);
                    document.getElementById("stat-pnl-sub").textContent = "Hruby: " + (grPnl >= 0 ? "+" : "") + grPnl.toFixed(2) + " $ | Poplatky: -" + fees.toFixed(2) + " $";
                }

                if (data.shadow_sar) {
                    const shWrEl = document.getElementById("ai-card-shadow-wr");
                    const shPnlEl = document.getElementById("ai-card-shadow-pnl");
                    if (shWrEl) shWrEl.textContent = Number(data.shadow_sar.win_rate || 0).toFixed(1) + "%";
                    if (shPnlEl) shPnlEl.textContent = Number(data.shadow_sar.total_trades || 0) + " obchodov · " + (Number(data.shadow_sar.net_pnl || 0) >= 0 ? "+" : "") + Number(data.shadow_sar.net_pnl || 0).toFixed(2) + " $";
                }

                renderAiAdvisorCard(data.ai_advisor);

                latestActiveTrades = data.active_trades || {};
                latestScannerData = data.scanner || {};
                renderActiveTrades(latestActiveTrades);
                renderScannerTable();
                renderHistoryTable(data.history || []);
                renderShadowTradesTable(data.shadow_sar);

                if (Array.isArray(data.log_entries)) {
                    latestLogEntries = data.log_entries;
                    renderLogs();
                }
                const retEl = document.getElementById("log-retention-info");
                if (retEl) retEl.textContent = "Retencia: 2h (24h archiv: " + Number(data.logs_24h_count || 0) + ") · Cistenie: " + (data.last_log_prune || "--");
            } catch (_) {}
        }

        document.addEventListener("DOMContentLoaded", () => {
            refreshStatus();
            refreshOkxTop24Volume(false);
            setInterval(refreshStatus, 4000);
            setInterval(() => refreshOkxTop24Volume(false), 30000);
        });
    </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    template = Template(HTML_TEMPLATE_CONTENT)
    return template.render(
        IS_BOT_ACTIVE=IS_BOT_ACTIVE,
        CURRENT_TIMEFRAME=CURRENT_TIMEFRAME,
        CURRENT_STAGE=CURRENT_STAGE,
        SETTINGS=SETTINGS,
        TOP_LIQUID_SYMBOLS=TOP_LIQUID_SYMBOLS,
    )


@app.get("/api/status")
async def get_status():
    _prune_old_logs()
    balance = await fetch_account_capital("USDC")
    stats = calculate_stats()
    shadow_stats = calculate_shadow_stats()
    ai_summary = get_ai_memory_summary()
    return JSONResponse({
        "is_bot_active": IS_BOT_ACTIVE,
        "tf": CURRENT_TIMEFRAME,
        "stage": CURRENT_STAGE,
        "market_regime": MARKET_REGIME,
        "is_sideways": IS_SIDEWAYS_MARKET,
        "block_bear_sideways_buys": bool(SETTINGS.get("block_bear_sideways_buys", True)),
        "use_btc_filter": SETTINGS.get("use_btc_filter", False),
        "compounding_enabled": SETTINGS.get("compounding_enabled", False),
        "max_parallel": SETTINGS.get("max_parallel", 4),
        "max_budget_cap": SETTINGS.get("max_budget_cap", 1000.0),
        "balance": round(balance, 2),
        "balance_ccy": ACTIVE_BALANCE_CCY,
        "symbols": TOP_LIQUID_SYMBOLS,
        "active_trades": ACTIVE_TRADES,
        "cycle_states": COIN_CYCLE_STATE,
        "scanner": MARKET_SCANNER_CACHE,
        "top_gainers": TOP_GAINER_SCANNER_CACHE,
        "top_gainer_pick": TOP_GAINER_PICK,
        "last_top_gainer_scan": LAST_TOP_GAINER_SCAN_STR,
        "stats": stats,
        "shadow_sar": {
            **shadow_stats,
            "open_trades": SHADOW_OPEN_TRADES,
            "recent_trades": SHADOW_CLOSED_TRADES[:40],
        },
        "ai_advisor": ai_summary,
        "history": CLOSED_TRADES_HISTORY[:60],
        "logs": SYSTEM_LOGS[:120],
        "log_entries": SYSTEM_LOG_ENTRIES[:120],
        "logs_24h_count": len(SYSTEM_LOG_24H_ENTRIES),
        "last_log_prune": LAST_LOG_PRUNE_STR,
        "settings": get_strategy_settings_dict(),
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
