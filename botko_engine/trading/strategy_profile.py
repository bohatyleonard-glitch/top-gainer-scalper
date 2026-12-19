"""Owner-editable strategy profile for the DEMO auto-trader.

The profile bundles every tunable the dashboard exposes: traded pairs, order
size, entry mode, APEX RSI zones and ExitManager protection levels. It is
validated with conservative bounds, persisted as JSON in ``engine_settings``
and applied to the running AutoTrader under its cycle lock, so a change never
lands in the middle of a cycle. Defaults are the APEX 6.12 values plus the
Render environment (BOTKO_AUTO_*), so an empty database behaves exactly as
before this module existed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from decimal import Decimal, InvalidOperation
import json
import os
from typing import Any

from botko_engine.positions.exit_manager import ExitSettings
from botko_engine.strategy.apex_612 import Apex612Settings
from botko_engine.strategy.indicators import SOURCES
from botko_engine.strategy.chop_filter import ChopFilterSettings
from botko_engine.strategy.market_filter import FILTER_INDICATORS, FILTER_TIMEFRAMES, MarketFilterSettings
from botko_engine.strategy.trend import (
    CANDLE_TYPES, HTF_CHOICES, T3_SIGNALS, HmaSettings, PsarSettings, T3Settings, TrendPullbackSettings,
)
from botko_engine.strategy.swing_fib import BUF_MODES as SF_BUF_MODES, SwingFibSettings
from botko_engine.strategy.volume_fib import FIB_LEVELS, MODES as VF_MODES, VolumeFibSettings

PROFILE_KEY = "strategy_profile_v1"
HISTORY_KEY = "strategy_profile_history_v1"
HISTORY_LIMIT = 20
TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "45m", "1H", "2H", "4H")
# 45m is built from 15m candles; only Swing Fib uses it.
SWING_ONLY_TIMEFRAMES = ("45m",)

# Recommended starting values per strategy (owner-requested defaults). Selecting a
# strategy in the dashboard pre-fills these; the owner can change and save anything.
# Rationale: a round trip costs ~0.2 % in fees, so exits aim for >= 1 % winners and
# slower timeframes/indicator settings avoid whipsaw seen in the 7-day backtests.
RECOMMENDED: dict[str, dict[str, Any]] = {
    "APEX_RSI": {
        "timeframe": "15m", "entry_mode": "A", "candle_type": "normal",
        "rsi_buy1_enabled": True, "rsi_buy1_level": "35",
        "rsi_buy2_enabled": True, "rsi_buy2_level": "40",
        "rsi_buy3_enabled": True, "rsi_buy3_level": "48",
        "rsi_sell_exit_enabled": False, "rsi_sell_level": "70",
        "hma_filter_enabled": True, "hma_filter_len": 24, "hma_filter_source": "close",
        "stop_loss_pct": "2.55", "break_even_activation_pct": "1", "break_even_reserve_pct": "0.3",
        "trailing_activation_pct": "1", "trailing_gap_pct": "0.35",
    },
    "PSAR": {
        "timeframe": "30m", "sar_start": "0.02", "sar_increment": "0.02", "sar_maximum": "0.2",
        "sar_candle_type": "normal", "sar_exit_on_red": True,
        "sar_t3_filter": True, "sar_t3_fast_len": 5, "sar_t3_slow_len": 8, "sar_t3_alpha": "0.7",
        "sar_use_atr_risk": False, "sar_stop_loss_enabled": True, "sar_stop_loss_pct": "2.5",
        "sar_take_profit_enabled": False,
    },
    "HMA": {
        "timeframe": "1H", "hma_len": 50, "hma_source": "close", "hma_candle_type": "normal",
        "hma_exit_on_red": True, "hma_exit_live": True, "hma_stop_loss_enabled": True, "hma_stop_loss_pct": "3",
        "hma_take_profit_enabled": False,
    },
    "T3": {
        "timeframe": "30m", "t3_fast_len": 5, "t3_slow_len": 8, "t3_alpha": "0.7", "t3_signal": "FILL",
        "t3_candle_type": "normal", "t3_exit_on_red": True, "t3_exit_live": True,
        "t3_stop_loss_enabled": True, "t3_stop_loss_pct": "2.5",
        "t3_take_profit_enabled": False,
    },
    "VOLUME_FIB": {
        "timeframe": "30m", "vf_mode": "BREAKOUT", "vf_fast_len": 5, "vf_slow_len": 20,
        "vf_signal_len": 9, "vf_pred_look": 3, "vf_pivot_len": 2,
        "vf_stop_loss_enabled": True, "vf_stop_loss_pct": "2",
        "vf_use_trailing": True, "vf_trail_pct": "2",
        "vf_use_breakeven": True, "vf_be_trigger_pct": "1",
        "vf_use_trailing_tp": True, "vf_ttp_trigger_pct": "1.2", "vf_ttp_callback_pct": "0.4",
        "vf_use_ha_exit": False,
    },
    "TREND_PULLBACK": {
        "timeframe": "30m", "tp_htf": "4H", "tp_trend_len": 200, "tp_use_btc": True, "tp_fast_len": 50,
        "tp_touch_pct": "0.3", "tp_lookback": 3, "tp_swing_len": 10, "tp_min_sl_pct": "1.5",
        "tp_max_sl_pct": "4", "tp_trail_r": "1", "tp_atr_len": 14, "tp_atr_mult": "4",
        "tp_exit_on_trend_end": True,
    },
    "SWING_FIB": {
        "timeframe": "45m", "sf_candle_type": "normal", "sf_rev_pct": "3", "sf_min_leg_pct": "4",
        "sf_max_leg_pct": "0", "sf_body_top": True, "sf_fib_tp_pct": "45", "sf_sl_pct": "1",
        "sf_buf_mode": "AUTO", "sf_buf_pct": "0.5", "sf_buf_5m": "0.2", "sf_buf_15m": "0.3",
        "sf_buf_30m": "0.4", "sf_buf_45m": "0.5", "sf_buf_1h": "0.6", "sf_buf_2h": "0.8", "sf_buf_4h": "1",
        "sf_wait_bars": 20, "sf_lock_enabled": True, "sf_trail_pct": "1",
    },
}
# Changing these while a strategy position or order is open would mix the
# state of two different strategies; they are locked until the bot is flat.
LOCKED_WHILE_OPEN = ("timeframe", "entry_mode", "strategy")
STRATEGIES = ("APEX_RSI", "VOLUME_FIB", "PSAR", "HMA", "TREND_PULLBACK", "T3", "SWING_FIB")


def _dec(value: Any, name: str, low: str, high: str) -> str:
    try:
        number = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, AttributeError):
        raise ValueError(f"{name}: neplatné číslo.") from None
    if not number.is_finite() or not Decimal(low) <= number <= Decimal(high):
        raise ValueError(f"{name} musí byť v rozsahu {low} až {high}.")
    return format(number.normalize(), "f")


def _int(value: Any, name: str, low: int, high: int) -> int:
    try:
        exact = Decimal(str(value).strip())
        if exact != exact.to_integral_value():
            raise ValueError
        number = int(exact)
    except (TypeError, ValueError, InvalidOperation):
        raise ValueError(f"{name}: neplatné celé číslo.") from None
    if not low <= number <= high:
        raise ValueError(f"{name} musí byť v rozsahu {low} až {high}.")
    return number


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "ano", "áno"}


@dataclass(frozen=True)
class StrategyProfile:
    # which strategy the bot trades with
    strategy: str = "APEX_RSI"
    # trading
    instruments: tuple[str, ...] = ()
    timeframe: str = "15m"
    order_usdc: str = "50"
    max_slippage_pct: str = "0.5"
    entry_mode: str = "A"
    max_parallel_trades: int = 3
    # APEX RSI entries / exit
    rsi_len: int = 14
    rsi_buy1_enabled: bool = True
    rsi_buy1_level: str = "35"
    rsi_buy2_enabled: bool = True
    rsi_buy2_level: str = "40"
    rsi_buy3_enabled: bool = True
    rsi_buy3_level: str = "52"
    rsi_sell_exit_enabled: bool = True
    rsi_sell_level: str = "70"
    rsi_smooth_enabled: bool = True
    rsi_smooth_type: str = "SMA"
    rsi_smooth_len: int = 3
    candle_type: str = "normal"
    rsi_15m_filter_enabled: bool = True
    require_fresh_buy_after_exit: bool = True
    reentry_cooldown_sec: int = 120
    # ExitManager protection
    stop_loss_pct: str = "2.55"
    break_even_activation_pct: str = "0.5"
    break_even_reserve_pct: str = "0.45"
    trailing_activation_pct: str = "0.75"
    trailing_gap_pct: str = "0.35"
    # Volume + Fibonacci strategy (own entry and exit rules)
    vf_mode: str = "ALL_GREEN"
    vf_fast_len: int = 5
    vf_slow_len: int = 20
    vf_signal_len: int = 9
    vf_pred_look: int = 3
    vf_require_prediction: bool = True
    vf_ema_len: int = 9
    vf_ema_cross_event: bool = False
    vf_pivot_len: int = 2
    vf_fib_level: str = "0.786"
    vf_fib_source: str = "HA"
    vf_stop_loss_enabled: bool = True
    vf_stop_loss_pct: str = "2"
    vf_use_trailing: bool = True
    vf_trail_pct: str = "1.5"
    vf_use_breakeven: bool = True
    vf_be_trigger_pct: str = "0.35"
    vf_use_trailing_tp: bool = True
    vf_ttp_trigger_pct: str = "0.8"
    vf_ttp_callback_pct: str = "0.2"
    vf_use_ha_exit: bool = True
    vf_ha_exit_consecutive: int = 2
    vf_fib_stop_enabled: bool = True
    # HMA filter for the RSI strategy: RSI buys only while the HMA is green
    hma_filter_enabled: bool = True
    hma_filter_len: int = 24
    hma_filter_source: str = "close"
    # Parabolic SAR strategy (Bjorgum SAR, long only on SPOT)
    sar_start: str = "0.043"
    sar_increment: str = "0.043"
    sar_maximum: str = "0.34"
    sar_candle_type: str = "normal"
    sar_exit_on_red: bool = True
    sar_t3_filter: bool = False
    sar_t3_fast_len: int = 5
    sar_t3_slow_len: int = 8
    sar_t3_alpha: str = "0.7"
    sar_use_atr_risk: bool = False
    sar_atr_len: int = 14
    sar_atr_sl_mult: str = "1.5"
    sar_atr_tp_mult: str = "3"
    sar_stop_loss_enabled: bool = True
    sar_stop_loss_pct: str = "2"
    sar_take_profit_enabled: bool = False
    sar_take_profit_pct: str = "1.5"
    # HMA strategy (BOTKO HMA BUY / SELL)
    hma_len: int = 24
    hma_source: str = "close"
    hma_candle_type: str = "normal"
    hma_exit_on_red: bool = True
    hma_exit_live: bool = True
    hma_stop_loss_enabled: bool = True
    hma_stop_loss_pct: str = "2"
    hma_take_profit_enabled: bool = False
    hma_take_profit_pct: str = "1.5"
    # T3 Bjorgum strategy
    t3_fast_len: int = 5
    t3_slow_len: int = 8
    t3_alpha: str = "0.7"
    t3_signal: str = "FILL"
    t3_candle_type: str = "normal"
    t3_exit_on_red: bool = True
    t3_exit_live: bool = True
    t3_stop_loss_enabled: bool = True
    t3_stop_loss_pct: str = "2"
    t3_take_profit_enabled: bool = False
    t3_take_profit_pct: str = "1.5"
    # Trend + pullback strategy
    tp_htf: str = "4H"
    tp_trend_len: int = 200
    tp_use_btc: bool = True
    tp_fast_len: int = 50
    tp_touch_pct: str = "0.3"
    tp_lookback: int = 3
    tp_swing_len: int = 10
    tp_min_sl_pct: str = "1.5"
    tp_max_sl_pct: str = "4"
    tp_trail_r: str = "1"
    tp_atr_len: int = 14
    tp_atr_mult: str = "4"
    tp_exit_on_trend_end: bool = True
    # Swing Fib 45: buy the return to a confirmed swing low, sell at the Fib level
    sf_candle_type: str = "normal"
    sf_rev_pct: str = "3"
    sf_min_leg_pct: str = "4"
    sf_max_leg_pct: str = "0"
    sf_body_top: bool = True
    sf_fib_tp_pct: str = "45"
    sf_sl_pct: str = "1"
    sf_buf_mode: str = "AUTO"
    sf_buf_pct: str = "0.5"
    sf_buf_5m: str = "0.2"
    sf_buf_15m: str = "0.3"
    sf_buf_30m: str = "0.4"
    sf_buf_45m: str = "0.5"
    sf_buf_1h: str = "0.6"
    sf_buf_2h: str = "0.8"
    sf_buf_4h: str = "1"
    sf_wait_bars: int = 20
    sf_lock_enabled: bool = True
    sf_trail_pct: str = "1"
    # Market filter (all strategies): buy only while BTC is above its EMA / its HMA rises.
    mf_enabled: bool = False
    mf_timeframe: str = "1H"
    mf_ema_len: int = 50
    mf_indicator: str = "EMA"
    # Chop filter (all strategies): no buys while the pair moves sideways (ADX of the pair).
    cf_enabled: bool = False
    cf_len: int = 14
    cf_min_adx: str = "20"

    # ------------------------------------------------------------ building
    @classmethod
    def defaults(cls) -> "StrategyProfile":
        """APEX 6.12 defaults combined with the Render environment."""
        from botko_engine.trading.autotrader import AutoTraderConfig, okx_bar

        env = AutoTraderConfig.from_env()
        apex, exits = Apex612Settings(), ExitSettings()
        raw = {
            "instruments": list(env.instruments), "timeframe": okx_bar(env.timeframe),
            "order_usdc": env.order_usdc, "max_slippage_pct": env.max_slippage_pct,
            "entry_mode": os.getenv("BOTKO_AUTO_ENTRY_MODE", "A").strip().upper() or "A",
            "max_parallel_trades": env.max_parallel_trades,
            "strategy": env.strategy if env.strategy in STRATEGIES else "APEX_RSI",
            **{f.name: getattr(apex, f.name) for f in fields(cls) if hasattr(apex, f.name)
               and f.name not in {"entry_mode"}},
            **{f.name: getattr(exits, f.name) for f in fields(cls) if hasattr(exits, f.name)},
            "hma_filter_enabled": True,
        }
        # Every strategy starts from its recommended values; the timeframe follows
        # the active strategy.
        for preset in RECOMMENDED.values():
            raw.update({k: v for k, v in preset.items() if k not in {"timeframe", "entry_mode"}})
        raw["timeframe"] = RECOMMENDED.get(raw["strategy"], {}).get("timeframe", raw["timeframe"])
        try:
            return cls.from_dict(raw)
        except ValueError:
            # A broken env value must not block the dashboard; keep APEX defaults.
            return cls.from_dict({**raw, "instruments": [], "order_usdc": "50",
                                  "max_slippage_pct": "0.5", "entry_mode": "A", "timeframe": "15m",
                                  "max_parallel_trades": 3, "strategy": "APEX_RSI"})

    @classmethod
    def from_dict(cls, data: dict[str, Any], base: "StrategyProfile | None" = None) -> "StrategyProfile":
        """Validate and normalise; unknown keys are rejected, missing keys come from ``base``."""
        if not isinstance(data, dict):
            raise ValueError("Nastavenia musia byť objekt.")
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - names)
        if unknown:
            raise ValueError(f"Neznáme nastavenie: {', '.join(unknown)}.")
        merged = {**(asdict(base) if base else asdict(cls())), **data}
        raw_pairs = merged["instruments"]
        if isinstance(raw_pairs, str):
            raw_pairs = raw_pairs.split(",")
        pairs = tuple(dict.fromkeys(str(p).strip().upper() for p in raw_pairs if str(p).strip()))
        if len(pairs) > 20:
            raise ValueError("Najviac 20 párov.")
        for pair in pairs:
            base_ccy, _, quote = pair.partition("-")
            if quote != "USDC" or not base_ccy.isalnum() or not 1 <= len(base_ccy) <= 15:
                raise ValueError(f"Povolené sú iba SPOT/USDC páry, nie {pair}.")
        timeframe = str(merged["timeframe"]).strip()
        timeframe = {"1h": "1H", "2h": "2H", "4h": "4H"}.get(timeframe, timeframe)
        if timeframe not in TIMEFRAMES:
            raise ValueError(f"Timeframe musí byť jeden z: {', '.join(TIMEFRAMES)}.")
        entry_mode = str(merged["entry_mode"]).strip().upper()
        if entry_mode not in {"A", "B"}:
            raise ValueError("Režim vstupov musí byť A alebo B.")
        smooth_type = str(merged["rsi_smooth_type"]).strip().upper()
        if smooth_type not in {"SMA", "EMA", "RMA"}:
            raise ValueError("Vyhladzovanie RSI musí byť SMA, EMA alebo RMA.")
        candle_type = str(merged["candle_type"]).strip().lower()
        if candle_type not in {"normal", "heikin_ashi"}:
            raise ValueError("Typ sviečok musí byť normal alebo heikin_ashi.")
        strategy = str(merged["strategy"]).strip().upper()
        if strategy not in STRATEGIES:
            raise ValueError("Stratégia musí byť APEX_RSI, VOLUME_FIB, PSAR, HMA, TREND_PULLBACK, T3 alebo SWING_FIB.")
        if timeframe in SWING_ONLY_TIMEFRAMES and strategy != "SWING_FIB":
            raise ValueError("Timeframe 45m (zložený z 15m sviečok) je iba pre stratégiu Swing Fib 45.")
        choices = {}
        for key, allowed, label in (("hma_filter_source", SOURCES, "HMA filter zdroj"),
                                    ("hma_source", SOURCES, "HMA zdroj"),
                                    ("sar_candle_type", CANDLE_TYPES, "SAR sviečky"),
                                    ("hma_candle_type", CANDLE_TYPES, "HMA sviečky"),
                                    ("t3_candle_type", CANDLE_TYPES, "T3 sviečky"),
                                    ("sf_candle_type", CANDLE_TYPES, "Swing Fib sviečky")):
            value = str(merged[key]).strip().lower()
            if value not in allowed:
                raise ValueError(f"{label}: povolené je {', '.join(allowed)}.")
            choices[key] = value
        t3_signal = str(merged["t3_signal"]).strip().upper()
        if t3_signal not in T3_SIGNALS:
            raise ValueError("T3 signál musí byť FILL (výplň) alebo FAST (rýchla čiara).")
        tp_htf = {"1h": "1H", "2h": "2H", "4h": "4H"}.get(str(merged["tp_htf"]).strip(), str(merged["tp_htf"]).strip())
        if tp_htf not in HTF_CHOICES:
            raise ValueError("Timeframe trendu musí byť 1H, 2H alebo 4H.")
        sf_buf_mode = str(merged["sf_buf_mode"]).strip().upper()
        if sf_buf_mode not in SF_BUF_MODES:
            raise ValueError("Swing Fib: nákup nad dnom musí byť AUTO alebo MANUAL.")
        mf_tf = {"1h": "1H", "4h": "4H"}.get(str(merged["mf_timeframe"]).strip(), str(merged["mf_timeframe"]).strip())
        if mf_tf not in FILTER_TIMEFRAMES:
            raise ValueError("Filter trhu: timeframe musí byť 15m, 30m, 1H alebo 4H.")
        mf_indicator = str(merged["mf_indicator"]).strip().upper()
        if mf_indicator not in FILTER_INDICATORS:
            raise ValueError("Filter trhu: čiara musí byť EMA alebo HMA.")
        vf_mode = str(merged["vf_mode"]).strip().upper()
        if vf_mode not in VF_MODES:
            raise ValueError("Neplatný režim stratégie Objem + Fib.")
        vf_fib = str(merged["vf_fib_level"]).strip()
        vf_fib = {"0.50": "0.5", ".5": "0.5"}.get(vf_fib, vf_fib)
        if vf_fib not in FIB_LEVELS:
            raise ValueError("Fibonacciho hladina musí byť 0.5, 0.618 alebo 0.786.")
        vf_source = str(merged["vf_fib_source"]).strip().upper()
        if vf_source not in {"HA", "REAL"}:
            raise ValueError("Zdroj Fibonacciho hladín musí byť HA alebo REAL.")
        profile = cls(
            strategy=strategy,
            **choices,
            hma_filter_enabled=_bool(merged["hma_filter_enabled"]),
            hma_filter_len=_int(merged["hma_filter_len"], "HMA filter dĺžka", 2, 200),
            sar_start=_dec(merged["sar_start"], "SAR štart", "0.001", "0.5"),
            sar_increment=_dec(merged["sar_increment"], "SAR krok", "0.001", "0.5"),
            sar_maximum=_dec(merged["sar_maximum"], "SAR maximum", "0.001", "1"),
            sar_exit_on_red=_bool(merged["sar_exit_on_red"]),
            sar_t3_filter=_bool(merged["sar_t3_filter"]),
            sar_t3_fast_len=_int(merged["sar_t3_fast_len"], "T3 rýchla dĺžka", 1, 50),
            sar_t3_slow_len=_int(merged["sar_t3_slow_len"], "T3 pomalá dĺžka", 1, 50),
            sar_t3_alpha=_dec(merged["sar_t3_alpha"], "T3 alpha", "0", "1"),
            sar_use_atr_risk=_bool(merged["sar_use_atr_risk"]),
            sar_atr_len=_int(merged["sar_atr_len"], "ATR dĺžka", 1, 100),
            sar_atr_sl_mult=_dec(merged["sar_atr_sl_mult"], "SL násobok ATR", "0.1", "20"),
            sar_atr_tp_mult=_dec(merged["sar_atr_tp_mult"], "TP násobok ATR", "0.1", "50"),
            sar_stop_loss_enabled=_bool(merged["sar_stop_loss_enabled"]),
            sar_stop_loss_pct=_dec(merged["sar_stop_loss_pct"], "SAR stop-loss (%)", "0.3", "25"),
            hma_len=_int(merged["hma_len"], "HMA dĺžka", 2, 200),
            hma_exit_on_red=_bool(merged["hma_exit_on_red"]),
            hma_exit_live=_bool(merged["hma_exit_live"]),
            t3_fast_len=_int(merged["t3_fast_len"], "T3 rýchla dĺžka", 1, 50),
            t3_slow_len=_int(merged["t3_slow_len"], "T3 pomalá dĺžka", 1, 50),
            t3_alpha=_dec(merged["t3_alpha"], "T3 alpha", "0", "1"),
            t3_signal=t3_signal,
            t3_exit_on_red=_bool(merged["t3_exit_on_red"]),
            t3_exit_live=_bool(merged["t3_exit_live"]),
            t3_stop_loss_enabled=_bool(merged["t3_stop_loss_enabled"]),
            t3_stop_loss_pct=_dec(merged["t3_stop_loss_pct"], "T3 stop-loss (%)", "0.3", "25"),
            hma_stop_loss_enabled=_bool(merged["hma_stop_loss_enabled"]),
            hma_stop_loss_pct=_dec(merged["hma_stop_loss_pct"], "HMA stop-loss (%)", "0.3", "25"),
            mf_enabled=_bool(merged["mf_enabled"]), mf_timeframe=mf_tf,
            mf_ema_len=_int(merged["mf_ema_len"], "Filter trhu – dĺžka čiary", 5, 200),
            mf_indicator=mf_indicator,
            cf_enabled=_bool(merged["cf_enabled"]),
            cf_len=_int(merged["cf_len"], "Poistka proti píle – dĺžka ADX", 5, 50),
            cf_min_adx=_dec(merged["cf_min_adx"], "Poistka proti píle – hranica ADX", "5", "60"),
            sar_take_profit_enabled=_bool(merged["sar_take_profit_enabled"]),
            sar_take_profit_pct=_dec(merged["sar_take_profit_pct"], "SAR predaj pri zisku (%)", "0.2", "50"),
            hma_take_profit_enabled=_bool(merged["hma_take_profit_enabled"]),
            hma_take_profit_pct=_dec(merged["hma_take_profit_pct"], "HMA predaj pri zisku (%)", "0.2", "50"),
            t3_take_profit_enabled=_bool(merged["t3_take_profit_enabled"]),
            t3_take_profit_pct=_dec(merged["t3_take_profit_pct"], "T3 predaj pri zisku (%)", "0.2", "50"),
            tp_htf=tp_htf,
            tp_trend_len=_int(merged["tp_trend_len"], "EMA trendu", 20, 250),
            tp_use_btc=_bool(merged["tp_use_btc"]),
            tp_fast_len=_int(merged["tp_fast_len"], "EMA pre spätný pokles", 5, 200),
            tp_touch_pct=_dec(merged["tp_touch_pct"], "Tolerancia dotyku EMA (%)", "0", "3"),
            tp_lookback=_int(merged["tp_lookback"], "Dotyk EMA v posledných sviečkach", 1, 20),
            tp_swing_len=_int(merged["tp_swing_len"], "Stop pod dnom sviečok", 2, 50),
            tp_min_sl_pct=_dec(merged["tp_min_sl_pct"], "Najmenší stop-loss (%)", "0.3", "15"),
            tp_max_sl_pct=_dec(merged["tp_max_sl_pct"], "Najväčší stop-loss (%)", "0.3", "15"),
            tp_trail_r=_dec(merged["tp_trail_r"], "Posuvný stop štart (× riziko)", "0", "10"),
            tp_atr_len=_int(merged["tp_atr_len"], "ATR dĺžka", 2, 100),
            tp_atr_mult=_dec(merged["tp_atr_mult"], "Posuvný stop ATR ×", "0.5", "10"),
            tp_exit_on_trend_end=_bool(merged["tp_exit_on_trend_end"]),
            sf_rev_pct=_dec(merged["sf_rev_pct"], "Swing Fib: odraz (%)", "0.5", "20"),
            sf_min_leg_pct=_dec(merged["sf_min_leg_pct"], "Swing Fib: najmenší pád (%)", "1", "50"),
            sf_max_leg_pct=_dec(merged["sf_max_leg_pct"], "Swing Fib: najväčší pád (%)", "0", "90"),
            sf_body_top=_bool(merged["sf_body_top"]),
            sf_fib_tp_pct=_dec(merged["sf_fib_tp_pct"], "Swing Fib: cieľová Fib hladina (%)", "10", "100"),
            sf_sl_pct=_dec(merged["sf_sl_pct"], "Swing Fib: stop pod dnom (%)", "0.1", "10"),
            sf_buf_mode=sf_buf_mode,
            sf_buf_pct=_dec(merged["sf_buf_pct"], "Swing Fib: nákup nad dnom (%)", "0", "5"),
            sf_buf_5m=_dec(merged["sf_buf_5m"], "Swing Fib: nákup nad dnom 5m (%)", "0", "5"),
            sf_buf_15m=_dec(merged["sf_buf_15m"], "Swing Fib: nákup nad dnom 15m (%)", "0", "5"),
            sf_buf_30m=_dec(merged["sf_buf_30m"], "Swing Fib: nákup nad dnom 30m (%)", "0", "5"),
            sf_buf_45m=_dec(merged["sf_buf_45m"], "Swing Fib: nákup nad dnom 45m (%)", "0", "5"),
            sf_buf_1h=_dec(merged["sf_buf_1h"], "Swing Fib: nákup nad dnom 1h (%)", "0", "5"),
            sf_buf_2h=_dec(merged["sf_buf_2h"], "Swing Fib: nákup nad dnom 2h (%)", "0", "5"),
            sf_buf_4h=_dec(merged["sf_buf_4h"], "Swing Fib: nákup nad dnom 4h (%)", "0", "5"),
            sf_wait_bars=_int(merged["sf_wait_bars"], "Swing Fib: čakanie limitu (sviečky)", 1, 200),
            sf_lock_enabled=_bool(merged["sf_lock_enabled"]),
            sf_trail_pct=_dec(merged["sf_trail_pct"], "Swing Fib: posuvný stop (%)", "0.1", "20"),
            vf_mode=vf_mode,
            vf_fast_len=_int(merged["vf_fast_len"], "Rýchla dĺžka objemu", 1, 100),
            vf_slow_len=_int(merged["vf_slow_len"], "Pomalá dĺžka objemu", 2, 200),
            vf_signal_len=_int(merged["vf_signal_len"], "Signálna čiara", 1, 100),
            vf_pred_look=_int(merged["vf_pred_look"], "Citlivosť predikcie", 1, 10),
            vf_require_prediction=_bool(merged["vf_require_prediction"]),
            vf_ema_len=_int(merged["vf_ema_len"], "Dĺžka EMA", 2, 100),
            vf_ema_cross_event=_bool(merged["vf_ema_cross_event"]),
            vf_pivot_len=_int(merged["vf_pivot_len"], "Pivot", 1, 10),
            vf_fib_level=vf_fib, vf_fib_source=vf_source,
            vf_stop_loss_enabled=_bool(merged["vf_stop_loss_enabled"]),
            vf_stop_loss_pct=_dec(merged["vf_stop_loss_pct"], "Stop-loss (%)", "0.3", "25"),
            vf_use_trailing=_bool(merged["vf_use_trailing"]),
            vf_trail_pct=_dec(merged["vf_trail_pct"], "Trailing stop (%)", "0.1", "10"),
            vf_use_breakeven=_bool(merged["vf_use_breakeven"]),
            vf_be_trigger_pct=_dec(merged["vf_be_trigger_pct"], "Break-even aktivácia (%)", "0.1", "5"),
            vf_use_trailing_tp=_bool(merged["vf_use_trailing_tp"]),
            vf_ttp_trigger_pct=_dec(merged["vf_ttp_trigger_pct"], "Trailing TP aktivácia (%)", "0.1", "10"),
            vf_ttp_callback_pct=_dec(merged["vf_ttp_callback_pct"], "Trailing TP odstup (%)", "0.05", "3"),
            vf_use_ha_exit=_bool(merged["vf_use_ha_exit"]),
            vf_ha_exit_consecutive=_int(merged["vf_ha_exit_consecutive"], "Počet červených HA sviečok", 1, 3),
            vf_fib_stop_enabled=_bool(merged["vf_fib_stop_enabled"]),
            instruments=pairs, timeframe=timeframe,
            order_usdc=_dec(merged["order_usdc"], "Suma na nákup (USDC)", "1", "1000"),
            max_slippage_pct=_dec(merged["max_slippage_pct"], "Max. sklz (%)", "0.05", "2"),
            entry_mode=entry_mode,
            max_parallel_trades=_int(merged["max_parallel_trades"], "Paralelné obchody", 1, 5),
            rsi_len=_int(merged["rsi_len"], "Dĺžka RSI", 2, 50),
            rsi_buy1_enabled=_bool(merged["rsi_buy1_enabled"]),
            rsi_buy1_level=_dec(merged["rsi_buy1_level"], "BUY zóna 1", "5", "95"),
            rsi_buy2_enabled=_bool(merged["rsi_buy2_enabled"]),
            rsi_buy2_level=_dec(merged["rsi_buy2_level"], "BUY zóna 2", "5", "95"),
            rsi_buy3_enabled=_bool(merged["rsi_buy3_enabled"]),
            rsi_buy3_level=_dec(merged["rsi_buy3_level"], "BUY zóna 3", "5", "95"),
            rsi_sell_exit_enabled=_bool(merged["rsi_sell_exit_enabled"]),
            rsi_sell_level=_dec(merged["rsi_sell_level"], "SELL úroveň RSI", "30", "98"),
            rsi_smooth_enabled=_bool(merged["rsi_smooth_enabled"]),
            rsi_smooth_type=smooth_type,
            rsi_smooth_len=_int(merged["rsi_smooth_len"], "Dĺžka vyhladzovania", 1, 30),
            candle_type=candle_type,
            rsi_15m_filter_enabled=_bool(merged["rsi_15m_filter_enabled"]),
            require_fresh_buy_after_exit=_bool(merged["require_fresh_buy_after_exit"]),
            reentry_cooldown_sec=_int(merged["reentry_cooldown_sec"], "Pauza po predaji (s)", 0, 86400),
            stop_loss_pct=_dec(merged["stop_loss_pct"], "Stop-loss (%)", "0.3", "25"),
            break_even_activation_pct=_dec(merged["break_even_activation_pct"], "BE aktivácia (%)", "0.1", "20"),
            break_even_reserve_pct=_dec(merged["break_even_reserve_pct"], "BE rezerva (%)", "0", "20"),
            trailing_activation_pct=_dec(merged["trailing_activation_pct"], "TTP aktivácia (%)", "0.1", "50"),
            trailing_gap_pct=_dec(merged["trailing_gap_pct"], "TTP odstup (%)", "0.05", "20"),
        )
        profile.check_relations()
        return profile

    def check_relations(self) -> None:
        self.volume_fib_settings()  # fast < slow, at least one protection, ...
        if Decimal(self.sar_maximum) < Decimal(self.sar_start):
            raise ValueError("SAR maximum musí byť aspoň taký ako SAR štart.")
        self.psar_settings()
        self.hma_settings()
        self.t3_settings()
        if Decimal(self.tp_min_sl_pct) > Decimal(self.tp_max_sl_pct):
            raise ValueError("Trend + pokles: najmenší stop-loss musí byť menší ako najväčší.")
        self.trend_pullback_settings()
        self.swing_fib_settings()
        if (self.vf_use_trailing_tp
                and Decimal(self.vf_ttp_callback_pct) >= Decimal(self.vf_ttp_trigger_pct)):
            raise ValueError("Objem + Fib: odstup trailing TP musí byť menší ako jeho aktivácia.")
        zones = [(n, Decimal(getattr(self, f"rsi_buy{n}_level")))
                 for n in (1, 2, 3) if getattr(self, f"rsi_buy{n}_enabled")]
        if not zones:
            raise ValueError("Zapni aspoň jednu BUY zónu.")
        levels = [level for _, level in zones]
        if levels != sorted(levels) or len(set(levels)) != len(levels):
            raise ValueError("BUY zóny musia rásť: zóna 1 < zóna 2 < zóna 3.")
        if Decimal(self.rsi_sell_level) <= levels[-1]:
            raise ValueError("SELL úroveň RSI musí byť vyššia ako najvyššia BUY zóna.")
        if Decimal(self.break_even_reserve_pct) > Decimal(self.break_even_activation_pct):
            raise ValueError("BE rezerva nesmie byť vyššia ako BE aktivácia.")
        if Decimal(self.trailing_gap_pct) >= Decimal(self.trailing_activation_pct):
            raise ValueError("TTP odstup musí byť menší ako TTP aktivácia, inak by predal so stratou.")

    # ------------------------------------------------------------ mapping
    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["instruments"] = list(self.instruments)
        return data

    def apex_settings(self, base: Apex612Settings | None = None) -> Apex612Settings:
        base = base or Apex612Settings()
        settings = replace(
            base, rsi_len=self.rsi_len,
            rsi_buy1_enabled=self.rsi_buy1_enabled, rsi_buy1_level=float(self.rsi_buy1_level),
            rsi_buy2_enabled=self.rsi_buy2_enabled, rsi_buy2_level=float(self.rsi_buy2_level),
            rsi_buy3_enabled=self.rsi_buy3_enabled, rsi_buy3_level=float(self.rsi_buy3_level),
            rsi_sell_exit_enabled=self.rsi_sell_exit_enabled, rsi_sell_level=float(self.rsi_sell_level),
            rsi_smooth_enabled=self.rsi_smooth_enabled, rsi_smooth_type=self.rsi_smooth_type,
            rsi_smooth_len=self.rsi_smooth_len, candle_type=self.candle_type,
            rsi_15m_filter_enabled=self.rsi_15m_filter_enabled,
            require_fresh_buy_after_exit=self.require_fresh_buy_after_exit,
            reentry_cooldown_sec=float(self.reentry_cooldown_sec), entry_mode=self.entry_mode,
            hma_filter_enabled=self.hma_filter_enabled, hma_filter_len=self.hma_filter_len,
            hma_filter_source=self.hma_filter_source,
        )
        settings.validate()
        return settings

    def volume_fib_settings(self) -> VolumeFibSettings:
        settings = VolumeFibSettings(
            mode=self.vf_mode, fast_len=self.vf_fast_len, slow_len=self.vf_slow_len,
            signal_len=self.vf_signal_len, pred_look=self.vf_pred_look,
            require_prediction=self.vf_require_prediction, ema_len=self.vf_ema_len,
            ema_cross_event=self.vf_ema_cross_event, pivot_len=self.vf_pivot_len,
            fib_level=self.vf_fib_level, fib_source=self.vf_fib_source,
            stop_loss_enabled=self.vf_stop_loss_enabled, stop_loss_pct=float(self.vf_stop_loss_pct),
            use_trailing=self.vf_use_trailing, trail_pct=float(self.vf_trail_pct),
            use_breakeven=self.vf_use_breakeven, be_trigger_pct=float(self.vf_be_trigger_pct),
            use_trailing_tp=self.vf_use_trailing_tp, ttp_trigger_pct=float(self.vf_ttp_trigger_pct),
            ttp_callback_pct=float(self.vf_ttp_callback_pct), use_ha_exit=self.vf_use_ha_exit,
            ha_exit_consecutive=self.vf_ha_exit_consecutive, fib_stop_enabled=self.vf_fib_stop_enabled,
        )
        settings.validate()
        return settings

    def psar_settings(self) -> PsarSettings:
        settings = PsarSettings(
            start=float(self.sar_start), increment=float(self.sar_increment), maximum=float(self.sar_maximum),
            candle_type=self.sar_candle_type, exit_on_red=self.sar_exit_on_red,
            t3_filter=self.sar_t3_filter, t3_fast_len=self.sar_t3_fast_len, t3_slow_len=self.sar_t3_slow_len,
            t3_alpha=float(self.sar_t3_alpha), use_atr_risk=self.sar_use_atr_risk, atr_len=self.sar_atr_len,
            atr_sl_mult=float(self.sar_atr_sl_mult), atr_tp_mult=float(self.sar_atr_tp_mult),
            stop_loss_enabled=self.sar_stop_loss_enabled, stop_loss_pct=float(self.sar_stop_loss_pct),
            take_profit_enabled=self.sar_take_profit_enabled, take_profit_pct=float(self.sar_take_profit_pct),
        )
        settings.validate()
        return settings

    def hma_settings(self) -> HmaSettings:
        settings = HmaSettings(
            length=self.hma_len, src=self.hma_source, candle_type=self.hma_candle_type,
            exit_on_red=self.hma_exit_on_red, exit_live=self.hma_exit_live,
            stop_loss_enabled=self.hma_stop_loss_enabled, stop_loss_pct=float(self.hma_stop_loss_pct),
            take_profit_enabled=self.hma_take_profit_enabled, take_profit_pct=float(self.hma_take_profit_pct),
        )
        settings.validate()
        return settings

    def t3_settings(self) -> T3Settings:
        settings = T3Settings(
            fast_len=self.t3_fast_len, slow_len=self.t3_slow_len, alpha=float(self.t3_alpha),
            signal=self.t3_signal, candle_type=self.t3_candle_type, exit_on_red=self.t3_exit_on_red,
            exit_live=self.t3_exit_live, stop_loss_enabled=self.t3_stop_loss_enabled,
            stop_loss_pct=float(self.t3_stop_loss_pct),
            take_profit_enabled=self.t3_take_profit_enabled, take_profit_pct=float(self.t3_take_profit_pct),
        )
        settings.validate()
        return settings

    def market_filter_settings(self) -> MarketFilterSettings:
        settings = MarketFilterSettings(enabled=self.mf_enabled, timeframe=self.mf_timeframe,
                                        ema_len=self.mf_ema_len, indicator=self.mf_indicator)
        settings.validate()
        return settings

    def chop_filter_settings(self) -> ChopFilterSettings:
        settings = ChopFilterSettings(enabled=self.cf_enabled, length=self.cf_len, min_adx=float(self.cf_min_adx))
        settings.validate()
        return settings

    def trend_pullback_settings(self) -> TrendPullbackSettings:
        settings = TrendPullbackSettings(
            htf=self.tp_htf, trend_len=self.tp_trend_len, use_btc=self.tp_use_btc, fast_len=self.tp_fast_len,
            touch_pct=float(self.tp_touch_pct), lookback=self.tp_lookback, swing_len=self.tp_swing_len,
            min_sl_pct=float(self.tp_min_sl_pct), max_sl_pct=float(self.tp_max_sl_pct),
            trail_r=float(self.tp_trail_r), atr_len=self.tp_atr_len, atr_mult=float(self.tp_atr_mult),
            exit_on_trend_end=self.tp_exit_on_trend_end,
        )
        settings.validate()
        return settings

    def swing_fib_settings(self) -> SwingFibSettings:
        settings = SwingFibSettings(
            candle_type=self.sf_candle_type, rev_pct=float(self.sf_rev_pct),
            min_leg_pct=float(self.sf_min_leg_pct), max_leg_pct=float(self.sf_max_leg_pct),
            body_top=self.sf_body_top, fib_tp_pct=float(self.sf_fib_tp_pct), sl_pct=float(self.sf_sl_pct),
            buf_mode=self.sf_buf_mode, buf_pct=float(self.sf_buf_pct),
            buf_5m=float(self.sf_buf_5m), buf_15m=float(self.sf_buf_15m), buf_30m=float(self.sf_buf_30m),
            buf_45m=float(self.sf_buf_45m), buf_1h=float(self.sf_buf_1h), buf_2h=float(self.sf_buf_2h),
            buf_4h=float(self.sf_buf_4h), wait_bars=self.sf_wait_bars, lock_enabled=self.sf_lock_enabled,
            trail_pct=float(self.sf_trail_pct),
        )
        settings.validate()
        return settings

    def exit_settings(self) -> ExitSettings:
        settings = ExitSettings(
            stop_loss_pct=Decimal(self.stop_loss_pct),
            break_even_activation_pct=Decimal(self.break_even_activation_pct),
            break_even_reserve_pct=Decimal(self.break_even_reserve_pct),
            trailing_activation_pct=Decimal(self.trailing_activation_pct),
            trailing_gap_pct=Decimal(self.trailing_gap_pct),
        )
        settings.validate()
        return settings

    def autotrader_config(self, base):
        return replace(base, instruments=tuple(self.instruments), timeframe=self.timeframe,
                       order_usdc=Decimal(self.order_usdc), max_slippage_pct=Decimal(self.max_slippage_pct),
                       max_parallel_trades=int(self.max_parallel_trades), strategy=self.strategy)

    def changes_from(self, other: "StrategyProfile") -> dict[str, list]:
        mine, theirs = self.as_dict(), other.as_dict()
        return {key: [theirs[key], mine[key]] for key in mine if mine[key] != theirs[key]}


# ------------------------------------------------------------------ storage
def load_profile(store) -> tuple[StrategyProfile, bool]:
    """Return (profile, saved). A corrupt saved profile falls back to defaults."""
    defaults = StrategyProfile.defaults()
    raw = store.get_engine_settings().get(PROFILE_KEY)
    if not raw:
        return defaults, False
    try:
        return StrategyProfile.from_dict(json.loads(raw), base=defaults), True
    except (ValueError, TypeError, json.JSONDecodeError):
        return defaults, False


def load_history(store) -> list[dict]:
    try:
        history = json.loads(store.get_engine_settings().get(HISTORY_KEY) or "[]")
        return history if isinstance(history, list) else []
    except json.JSONDecodeError:
        return []


def save_profile(store, profile: StrategyProfile, previous: StrategyProfile, now_ms: int,
                 note: str = "") -> dict[str, list]:
    changes = profile.changes_from(previous)
    history = load_history(store)
    if changes:
        history = ([{"at_ms": now_ms, "changes": changes, "note": note[:120]}] + history)[:HISTORY_LIMIT]
    store.save_engine_settings({
        PROFILE_KEY: json.dumps(profile.as_dict(), sort_keys=True),
        HISTORY_KEY: json.dumps(history, sort_keys=True),
    }, now_ms)
    return changes


def clear_profile(store, now_ms: int) -> None:
    store.save_engine_settings({PROFILE_KEY: ""}, now_ms)
