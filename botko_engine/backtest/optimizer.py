"""Nájdi najlepšie nastavenie": try a small grid of settings for every strategy.

Read-only, never orders. Every candidate starts from the strategy's RECOMMENDED
values plus a few overrides, is replayed on the same past LIVE candles as the
normal backtest, and its trades are split by time:

* first part (~2/3 of the period) = "hľadanie" (search),
* last part (~1/3) = "overenie" (check on days the ranking did not favour).

A candidate counts as VERIFIED only when it is profitable after fees in both
parts. The search is deliberately small (about two dozen candidates) so it
finishes in minutes on the Render instance and does not over-fit.
"""
from __future__ import annotations

import copy
from typing import Any, Callable

from botko_engine.backtest.engine import sim_rows, WINDOW, JobCancelled, _MemoryStore, replay
from botko_engine.positions.exit_manager import ExitManager
from botko_engine.strategy import Apex612Strategy
from botko_engine.strategy.swing_fib import SwingFibStrategy
from botko_engine.strategy.trend import HmaStrategy, PsarStrategy, T3Strategy, TrendPullbackStrategy
from botko_engine.strategy.volume_fib import VolumeFibStrategy
from botko_engine.trading.strategy_profile import RECOMMENDED, StrategyProfile

# (label, overrides on top of RECOMMENDED[strategy])
VARIANTS: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "APEX_RSI": [
        ("odporúčané", {}),
        ("Heikin-Ashi sviečky", {"candle_type": "heikin_ashi"}),
        ("bez HMA filtra", {"hma_filter_enabled": False}),
        ("väčší posuvný zisk", {"break_even_activation_pct": "1.2", "trailing_activation_pct": "1.5",
                                "trailing_gap_pct": "0.5"}),
    ],
    "VOLUME_FIB": [
        ("prieraz (BREAKOUT)", {}),
        ("všetky zelené", {"vf_mode": "ALL_GREEN"}),
        ("dotyk Fib", {"vf_mode": "FIB_TOUCH"}),
        ("prieraz · širší stop", {"vf_stop_loss_pct": "3", "vf_trail_pct": "3"}),
        ("všetky zelené · širší stop", {"vf_mode": "ALL_GREEN", "vf_stop_loss_pct": "3", "vf_trail_pct": "3"}),
        ("prieraz · bez break-even", {"vf_use_breakeven": False}),
    ],
    "PSAR": [
        ("0.02/0.02/0.2 · T3", {}),
        ("bez T3 filtra", {"sar_t3_filter": False}),
        ("pomalší SAR 0.01/0.01/0.1", {"sar_start": "0.01", "sar_increment": "0.01", "sar_maximum": "0.1"}),
        ("rýchly SAR 0.043/0.043/0.34", {"sar_start": "0.043", "sar_increment": "0.043", "sar_maximum": "0.34"}),
        ("širší stop-loss 4 %", {"sar_stop_loss_pct": "4"}),
        ("0.02/0.02/0.2 · T3 · Heikin-Ashi", {"sar_candle_type": "heikin_ashi"}),
        ("0.02/0.02/0.2 · T3 · zisk 1 %", {"sar_take_profit_enabled": True, "sar_take_profit_pct": "1"}),
        ("0.02/0.02/0.2 · T3 · zisk 1.5 %", {"sar_take_profit_enabled": True, "sar_take_profit_pct": "1.5"}),
        ("0.02/0.02/0.2 · T3 · zisk 2 %", {"sar_take_profit_enabled": True, "sar_take_profit_pct": "2"}),
    ],
    "HMA": [
        ("HMA 50 · predaj na živej sviečke", {}),
        ("HMA 50 · Heikin-Ashi · živá sviečka", {"hma_candle_type": "heikin_ashi"}),
        ("HMA 24 · živá sviečka", {"hma_len": 24}),
        ("HMA 24 · Heikin-Ashi · živá sviečka", {"hma_len": 24, "hma_candle_type": "heikin_ashi"}),
        ("HMA 80 · živá sviečka", {"hma_len": 80}),
        ("HMA 50 · predaj až na uzavretej", {"hma_exit_live": False}),
        ("HMA 50 · Heikin-Ashi · na uzavretej", {"hma_exit_live": False, "hma_candle_type": "heikin_ashi"}),
        ("HMA 50 · živá sviečka · zisk 1 %", {"hma_take_profit_enabled": True, "hma_take_profit_pct": "1"}),
        ("HMA 50 · živá sviečka · zisk 1.5 %", {"hma_take_profit_enabled": True, "hma_take_profit_pct": "1.5"}),
        ("HMA 50 · živá sviečka · zisk 2 %", {"hma_take_profit_enabled": True, "hma_take_profit_pct": "2"}),
    ],
    "T3": [
        ("T3 5/8 výplň · živá sviečka", {}),
        ("T3 5/8 výplň · Heikin-Ashi", {"t3_candle_type": "heikin_ashi"}),
        ("T3 rýchla čiara · živá sviečka", {"t3_signal": "FAST"}),
        ("T3 rýchla čiara · Heikin-Ashi", {"t3_signal": "FAST", "t3_candle_type": "heikin_ashi"}),
        ("T3 5/8 výplň · predaj až na uzavretej", {"t3_exit_live": False}),
        ("T3 8/13 výplň · živá sviečka", {"t3_fast_len": 8, "t3_slow_len": 13}),
        ("T3 8/13 výplň · zisk 1 %", {"t3_fast_len": 8, "t3_slow_len": 13,
                                      "t3_take_profit_enabled": True, "t3_take_profit_pct": "1"}),
        ("T3 8/13 výplň · zisk 1.5 %", {"t3_fast_len": 8, "t3_slow_len": 13,
                                        "t3_take_profit_enabled": True, "t3_take_profit_pct": "1.5"}),
        ("T3 8/13 výplň · zisk 2 %", {"t3_fast_len": 8, "t3_slow_len": 13,
                                      "t3_take_profit_enabled": True, "t3_take_profit_pct": "2"}),
    ],
    "TREND_PULLBACK": [
        ("odporúčané (s BTC)", {}),
        ("bez filtra BTC", {"tp_use_btc": False}),
        ("posuvný stop ATR × 3", {"tp_atr_mult": "3"}),
        ("rýchlejšia EMA 20", {"tp_fast_len": 20}),
    ],
    "SWING_FIB": [
        ("odporúčané (pád 4 %, zámok + 1 %)", {}),
        ("pevný cieľ bez zámku", {"sf_lock_enabled": False}),
        ("zámok + posuv 2 %", {"sf_trail_pct": "2"}),
        ("väčšie pády 8 %", {"sf_min_leg_pct": "8"}),
        ("Heikin-Ashi sviečky", {"sf_candle_type": "heikin_ashi"}),
    ],
}

CHOP_LEN = 14          # "poistka proti píle" tested by the optimizer: ADX(14) of the pair >= 20
CHOP_MIN_ADX = 20
MAX_ROWS = 150

_CLASSES = {"VOLUME_FIB": (VolumeFibStrategy, "volume_fib_settings"), "PSAR": (PsarStrategy, "psar_settings"),
            "HMA": (HmaStrategy, "hma_settings"), "T3": (T3Strategy, "t3_settings"), "TREND_PULLBACK": (TrendPullbackStrategy, "trend_pullback_settings"),
            "SWING_FIB": (SwingFibStrategy, "swing_fib_settings")}


def candidates(timeframe: str, strategies: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """Valid candidate profiles: strategy, label, settings shown to the owner, profile."""
    base = StrategyProfile.defaults()
    out = []
    for key, variants in VARIANTS.items():
        if strategies and key not in strategies:
            continue
        for label, overrides in variants:
            settings = {**RECOMMENDED.get(key, {}), **overrides}
            settings.pop("timeframe", None)
            try:
                profile = StrategyProfile.from_dict(
                    {**base.as_dict(), **settings, "strategy": key, "timeframe": timeframe}, base=base)
            except ValueError:
                continue
            out.append({"id": f"{key}:{label}", "strategy": key, "label": label, "settings": settings,
                        "profile": profile})
    return out


def make_strategy(candidate: dict[str, Any]):
    profile: StrategyProfile = candidate["profile"]
    key = candidate["strategy"]
    if key == "APEX_RSI":
        return Apex612Strategy(lambda *a: {}, profile.apex_settings()), profile.exit_settings()
    cls, method = _CLASSES[key]
    return cls(lambda *a: {}, getattr(profile, method)()), None


def _equity_drawdown(trades: list[dict]) -> float:
    equity = peak = max_dd = 0.0
    for t in sorted(trades, key=lambda t: t["closed_ms"]):
        equity += t["pct"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return round(max_dd, 2)


def score(candidate: dict[str, Any], per_pair: dict[str, list[dict]], split_ms: int) -> dict[str, Any]:
    trades = [t for ts in per_pair.values() for t in ts]
    pcts = [t["pct"] for t in trades]
    wins = [p for p in pcts if p > 0]
    losses = [p for p in pcts if p <= 0]
    search = round(sum(t["pct"] for t in trades if t["opened_ms"] < split_ms), 2)
    check = round(sum(t["pct"] for t in trades if t["opened_ms"] >= split_ms), 2)
    pairs = []
    for instrument, ts in per_pair.items():
        total = sum(t["pct"] for t in ts)
        late = sum(t["pct"] for t in ts if t["opened_ms"] >= split_ms)
        pairs.append({"instrument": instrument, "total_pct": round(total, 2), "check_pct": round(late, 2),
                      "trades": len(ts)})
    # Suggested pairs: profitable overall and not losing in the check part.
    good = sorted((p for p in pairs if p["total_pct"] > 0 and p["check_pct"] >= 0 and p["trades"] >= 1),
                  key=lambda p: p["total_pct"], reverse=True)
    verified = search > 0 and check > 0 and len(pcts) >= 4
    return {
        "id": candidate["id"], "strategy": candidate["strategy"], "label": candidate["label"],
        "settings": candidate["settings"], "trades": len(pcts),
        "win_rate_pct": round(len(wins) / len(pcts) * 100, 1) if pcts else None,
        "total_pct": round(sum(pcts), 2), "avg_pct": round(sum(pcts) / len(pcts), 3) if pcts else None,
        "search_pct": search, "check_pct": check, "verified": verified,
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "max_drawdown_pct": _equity_drawdown(trades),
        "pairs_positive": sum(1 for p in pairs if p["total_pct"] > 0), "pairs": len(pairs),
        "suggested_pairs": [p["instrument"] for p in good][:8],
        "suggested_total_pct": round(sum(p["total_pct"] for p in good[:8]), 2),
    }


def optimize(data: dict[str, list[list]], timeframe: str, *, feeds: dict | None = None, fee_pct: float = 0.1,
             strategies: tuple[str, ...] | None = None, progress: Callable[[int, int], None] | None = None,
             yield_every: int = 25, filters: dict | None = None,
             tick: Callable[[], None] | None = None, chop: dict | None = None) -> dict[str, Any]:
    """``filters``: {label: TrendSeries} of BTC. Every candidate is also scored
    "with market filter": the same trades minus those opened while BTC was not
    up (a fast what-if; the live filter blocks exactly those buys).
    ``chop``: {pair: AdxSeries}; every row is also scored with the chop filter
    ("poistka proti píle": no buy while the pair's ADX is under the limit)."""
    cands = candidates(timeframe, strategies)
    starts = [int(c[min(WINDOW, len(c) - 1)][0]) for c in data.values() if c]
    ends = [int(c[-1][0]) for c in data.values() if c]
    split_ms = (min(starts) + (max(ends) - min(starts)) * 2 // 3) if starts else 0
    total = len(cands) * len(data)
    done = 0
    results = []
    sims: dict[str, list[dict]] = {}
    for cand in cands:
        per_pair: dict[str, list[dict]] = {}
        errors = 0
        for instrument, candles in data.items():
            try:
                strategy, exit_settings = make_strategy(cand)
                exits = ExitManager(_MemoryStore(), copy.deepcopy(exit_settings), namespace="OPTIMIZER") \
                    if exit_settings is not None else None
                r = replay(instrument, candles, strategy, timeframe, exits=exits, fee_pct=fee_pct,
                           yield_every=yield_every, feeds=feeds, keep_trades=True, tick=tick)
                per_pair[instrument] = r["all_trades"]
                sims.setdefault(cand["id"], []).extend(sim_rows(instrument, r))
            except JobCancelled:
                raise
            except Exception:   # one broken pair must not stop the search
                errors += 1
            done += 1
            if progress:
                progress(done, total)
        cand_sims = sims.get(cand["id"], [])
        variants = [("", {"mf_enabled": False}, lambda t: True, "")]
        for tf, series in (filters or {}).items():
            mf = {"mf_enabled": True, "mf_timeframe": getattr(series, "timeframe", tf),
                  "mf_ema_len": getattr(series, "length", 50), "mf_indicator": getattr(series, "indicator", "EMA")}
            variants.append((f" + filter trhu {tf}", mf, (lambda t, s=series: bool(s.up_at(t["opened_ms"]))), tf))
        for suffix, mf, keep_market, tf in variants:
            for with_chop in ((False, True) if chop else (False,)):
                def keep(t, pair, keep_market=keep_market, with_chop=with_chop):
                    if not keep_market(t):
                        return False
                    if not with_chop:
                        return True
                    value = chop[pair].at(t["opened_ms"]) if pair in chop else None
                    return value is not None and value >= CHOP_MIN_ADX
                kept = {p: [t for t in ts if keep(t, p)] for p, ts in per_pair.items()}
                settings = {**cand["settings"], **mf, "cf_enabled": with_chop}
                if with_chop:
                    settings.update({"cf_len": CHOP_LEN, "cf_min_adx": str(CHOP_MIN_ADX)})
                cid = cand["id"] + (f"|filter:{tf}" if tf else "") + ("|chop" if with_chop else "")
                label = cand["label"] + suffix + (" + poistka proti píle" if with_chop else "")
                row = score({**cand, "id": cid, "label": label, "settings": settings}, kept, split_ms)
                row["errors"] = errors
                row["market_filter"] = tf
                row["chop_filter"] = with_chop
                if tf or with_chop:
                    row["blocked_trades"] = sum(len(ts) for ts in per_pair.values()) - row["trades"]
                    sims[cid] = [t for t in cand_sims if keep(t, t.get("instrument", ""))]
                results.append(row)
    # Verified first, then by total; a candidate that never traded says nothing and goes last.
    results.sort(key=lambda r: (r["verified"], r["trades"] > 0, r["total_pct"]), reverse=True)
    best_per_strategy = {}
    for r in results:
        best_per_strategy.setdefault(r["strategy"], r["id"])
    scored = len(results)
    # Keep the answer small (the dashboard polls it): the best rows plus the best of each strategy.
    keep_ids = {r["id"] for r in results[:MAX_ROWS]} | set(best_per_strategy.values())
    results = [r for r in results if r["id"] in keep_ids]
    sims = {k: v for k, v in sims.items() if k in keep_ids}
    return {"candidates": results, "split_ms": split_ms, "best_per_strategy": best_per_strategy,
            "tested": len(cands), "scored": scored, "_trades": sims}
