"""SWING_FIB ("Swing Fib 45") – buy the return to a confirmed swing low, sell at the Fib level.

The owner's TradingView indicator BOTKO_SWING_FIB45 (v6, "Limit na dne"):

1. Vrchol (100 %) = the highest candle BODY top (or wick). It counts once the
   price falls ``rev_pct`` % below it; smaller bounces do not move it. A price
   above the vrchol cancels the leg.
2. Dno (0 %) = the lowest wick since the vrchol.
3. The drop vrchol -> dno must be at least ``min_leg_pct`` % (and at most
   ``max_leg_pct`` %, 0 = no limit).
4. The dno is confirmed when a candle CLOSES ``rev_pct`` % above it.
5. Then a buy limit waits just above the dno (dno + buffer %, per timeframe).
6. The limit waits ``wait_bars`` candles; it is cancelled when the price reaches
   the target first or the time runs out.
7. After the fill: target = dno + ``fib_tp_pct`` % of the drop, stop = ``sl_pct`` %
   under the dno.
8. Profit lock (``lock_enabled``): at the target the stop moves to the target and
   then follows ``trail_pct`` % under the highest price; it sells at that stop, at
   least at the target level. Off = a fixed take-profit at the target.

Heikin-Ashi mode finds vrcholy and dná on HA candles; the buy, the stop and the
target are always checked against REAL prices.

Live bot: the limit is not left on the exchange. While the limit is valid and
the live price is at or under it, ``evaluate`` reports BUY together with
``limit_price``; the auto-trader then sends an IOC order priced at most at the
limit (a real limit's price), so it never pays more. Everything is recomputed
from closed candles on every check, so a restart loses nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from botko_engine.strategy.indicators import heikin_ashi, parse_okx_candles
from botko_engine.strategy.trend import CANDLE_TYPES, _TrendStrategy

TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "45m": 2_700_000,
         "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000}
BUF_MODES = ("AUTO", "MANUAL")
# Recommended "% above the dno" per timeframe (owner-agreed table).
BUF_AUTO = {"5m": 0.2, "15m": 0.3, "30m": 0.4, "45m": 0.5, "1h": 0.6, "2h": 0.8, "4h": 1.0}
BUF_FIELDS = {"1m": "buf_5m", "3m": "buf_5m", "5m": "buf_5m", "15m": "buf_15m", "30m": "buf_30m",
              "45m": "buf_45m", "1h": "buf_1h", "2h": "buf_2h", "4h": "buf_4h"}


@dataclass
class SwingFibSettings:
    candle_type: str = "normal"     # normal | heikin_ashi (vrcholy and dná only)
    rev_pct: float = 3.0            # vrchol counts after this drop, dno after this bounce (close)
    min_leg_pct: float = 4.0        # smallest drop vrchol -> dno that is traded
    max_leg_pct: float = 0.0        # biggest drop that is traded (0 = no limit)
    body_top: bool = True           # vrchol at the candle body top, not the wick
    fib_tp_pct: float = 45.0        # target = dno + this % of the drop
    sl_pct: float = 1.0             # stop this % under the dno
    buf_mode: str = "AUTO"          # AUTO = the per-timeframe table, MANUAL = buf_pct everywhere
    buf_pct: float = 0.5
    buf_5m: float = 0.2
    buf_15m: float = 0.3
    buf_30m: float = 0.4
    buf_45m: float = 0.5
    buf_1h: float = 0.6
    buf_2h: float = 0.8
    buf_4h: float = 1.0
    wait_bars: int = 20             # how many candles the buy limit waits
    lock_enabled: bool = True       # profit lock at the target + trailing stop
    trail_pct: float = 1.0          # trailing distance under the highest price after the lock

    def validate(self) -> None:
        if str(self.candle_type) not in CANDLE_TYPES:
            raise ValueError("Typ sviečok musí byť normal alebo heikin_ashi.")
        if not 0.5 <= float(self.rev_pct) <= 20:
            raise ValueError("Swing Fib: odraz musí byť 0.5 až 20 %.")
        if not 1 <= float(self.min_leg_pct) <= 50:
            raise ValueError("Swing Fib: najmenší pád musí byť 1 až 50 %.")
        if float(self.max_leg_pct) and not float(self.min_leg_pct) <= float(self.max_leg_pct) <= 90:
            raise ValueError("Swing Fib: najväčší pád musí byť 0 (bez limitu) alebo od najmenšieho pádu do 90 %.")
        if not 10 <= float(self.fib_tp_pct) <= 100:
            raise ValueError("Swing Fib: cieľová Fib hladina musí byť 10 až 100 %.")
        if not 0.1 <= float(self.sl_pct) <= 10:
            raise ValueError("Swing Fib: stop pod dnom musí byť 0.1 až 10 %.")
        if str(self.buf_mode) not in BUF_MODES:
            raise ValueError("Swing Fib: nákup nad dnom musí byť AUTO alebo MANUAL.")
        for name in ("buf_pct", *sorted(set(BUF_FIELDS.values()))):
            if not 0 <= float(getattr(self, name)) <= 5:
                raise ValueError("Swing Fib: nákup nad dnom musí byť 0 až 5 %.")
        if not 1 <= int(self.wait_bars) <= 200:
            raise ValueError("Swing Fib: čakanie limitu musí byť 1 až 200 sviečok.")
        if not 0.1 <= float(self.trail_pct) <= 20:
            raise ValueError("Swing Fib: posuvný stop musí byť 0.1 až 20 %.")

    def buffer_pct(self, tf: str) -> float:
        if str(self.buf_mode) == "MANUAL":
            return float(self.buf_pct)
        return float(getattr(self, BUF_FIELDS.get(str(tf).lower(), "buf_15m")))


def simulate(real: list[dict], chart: list[dict], s: SwingFibSettings, tf: str) -> dict[str, Any]:
    """Replay the indicator over closed candles (``chart`` = real or HA, same length).

    Returns the zigzag state, the still-waiting buy limit (``pending``), the
    simulated open trade (``active``) and every setup (for exits of older buys).
    """
    rev, buf = float(s.rev_pct) / 100, s.buffer_pct(tf) / 100
    sl, fib = float(s.sl_pct) / 100, float(s.fib_tp_pct) / 100
    trail = float(s.trail_pct) / 100
    zdir, zhi, zsh, zlo = 1, None, None, None
    act: dict | None = None
    pend: dict | None = None
    setups: list[dict] = []
    for r, c in zip(real, chart):
        o, h, low = r["open"], r["high"], r["low"]
        # 1) simulated open trade (real prices)
        if act:
            if not act["locked"]:
                if low <= act["sl"]:
                    act = None
                elif h >= act["tp"]:
                    if s.lock_enabled:
                        act.update(locked=True, peak=h, stop=max(act["tp"], h * (1 - trail)))
                    else:
                        act = None
            elif low <= act["stop"]:
                act = None
            else:
                act["peak"] = max(act["peak"], h)
                act["stop"] = max(act["stop"], act["peak"] * (1 - trail))
        # 2) waiting buy limit (real prices)
        if pend and not act:
            if low <= pend["px"]:
                pend["filled_ts"] = r["ts"]
                act = {**pend, "locked": False, "peak": None, "stop": pend["sl"]}
                pend = None
                if low <= act["sl"]:
                    act = None
            elif h >= pend["tp"] or pend["age"] >= int(s.wait_bars):
                pend["cancelled_ts"] = r["ts"]
                pend = None
            else:
                pend["age"] += 1
        # 3) vrchol / dno (chart candles: real or Heikin-Ashi)
        top = max(c["open"], c["close"]) if s.body_top else c["high"]
        if zdir == 1:
            if zhi is None or top > zhi:
                zhi = top
            if c["low"] <= zhi * (1 - rev):
                zsh, zdir, zlo = zhi, -1, c["low"]
            continue
        if top > zsh:
            zdir, zhi = 1, top
            continue
        zlo = min(zlo, c["low"])
        if c["close"] < zlo * (1 + rev):
            continue
        drop = zsh - zlo
        leg = drop / zsh * 100
        tp = zlo + fib * drop
        if leg >= float(s.min_leg_pct):
            zdir, zhi = 1, top
            if float(s.max_leg_pct) and leg > float(s.max_leg_pct):
                continue
            if not act and not pend:
                pend = {"px": zlo * (1 + buf), "tp": tp, "sl": zlo * (1 - sl), "lo": zlo, "sh": zsh,
                        "leg": leg, "age": 0, "created_ts": r["ts"]}
                setups.append(pend)
        elif h >= tp:
            zdir, zhi = 1, top
    return {"dir": zdir, "sh": zsh if zdir == -1 else None, "lo": zlo if zdir == -1 else None,
            "pending": pend, "active": act, "setups": setups}


def _levels(setup: dict) -> dict:
    return {k: setup[k] for k in ("px", "tp", "sl", "lo", "sh", "leg", "created_ts") if k in setup}


class SwingFibStrategy(_TrendStrategy):
    STRATEGY_NAME = "BOTKO_SWING_FIB_V1"
    STRATEGY_KEY = "SWING_FIB"

    def __init__(self, candle_reader: Callable[[str, str, int], dict], settings=None, state_store=None):
        self.setups: dict[str, dict] = {}
        super().__init__(candle_reader, settings, state_store)
        if state_store is not None and callable(getattr(state_store, "load_strategy_states", None)):
            for coin, state in state_store.load_strategy_states(self.STRATEGY_NAME).items():
                if isinstance(state.get("setup"), dict):
                    self.setups[coin] = dict(state["setup"])

    @staticmethod
    def default_settings() -> SwingFibSettings:
        return SwingFibSettings()

    def _min_candles(self) -> int:
        return 30

    # ------------------------------------------------------------- candles
    def _rows(self, symbol: str, tf: str) -> tuple[list[dict], dict | None]:
        """Closed candles (oldest first) and the still-forming candle, if any."""
        response = self.candle_reader(symbol, tf, 300)
        if not isinstance(response, dict) or response.get("code") not in (None, "0"):
            return [], None
        rows = parse_okx_candles(response.get("data") or [])
        real = [c for c in rows if c["confirm"] == "1"]
        forming = rows[-1] if rows and rows[-1]["confirm"] != "1" else None
        if forming is not None and real and forming["ts"] <= real[-1]["ts"]:
            forming = None
        return real, forming

    def _save(self, coin: str) -> None:
        saver = getattr(self.state_store, "save_strategy_state", None)
        if callable(saver):
            saver(self.STRATEGY_NAME, coin, {"last_sell_candle": self.last_sell_candle.get(coin, ""),
                                             "setup": self.setups.get(coin)})

    # ---------------------------------------------------------- interface
    def evaluate(self, symbol: str, bar_tf: str = "15m", *, exit_only_for_active: bool = False) -> dict:
        s = self.settings
        s.validate()
        coin = symbol.split("-")[0].upper()
        tf = str(bar_tf or "15m")
        real, forming = self._rows(symbol, tf)
        base = {"symbol": symbol, "sell": False, "strategy": self.STRATEGY_KEY, "rsi": None,
                "rsi_previous": None, "timeframe": tf}
        if len(real) < self._min_candles():
            return {**base, "signal": "NO_DATA", "buy": False, "block_reason": "Nedostatok potvrdených sviečok",
                    "signal_candle_ts": "", "price": None}
        chart = heikin_ashi(real) if str(s.candle_type) == "heikin_ashi" else real
        sim = simulate(real, chart, s, tf)
        pend = sim["pending"]
        live = forming["close"] if forming else None
        candle_ts = str(real[-1]["ts"])
        active = coin in self.active_positions
        buy, block = False, ""
        if pend:
            left = int(s.wait_bars) - int(pend["age"])
            note = (f"Nákupný limit {pend['px']:.6g} (dno {pend['lo']:.6g}, pád {pend['leg']:.1f} %) · "
                    f"cieľ {pend['tp']:.6g} · stop {pend['sl']:.6g} · čaká ešte {left} sviečok")
            if live is not None and live <= pend["sl"]:
                block = "Cena prepadla pod stop – tento nákup sa ruší"
            elif live is not None and live <= pend["px"]:
                buy = True
        elif sim["dir"] == -1:
            drop = (sim["sh"] - sim["lo"]) / sim["sh"] * 100
            note = (f"Pád od vrcholu {sim['sh']:.6g}: {drop:.1f} % · čaká na odraz "
                    f"{float(s.rev_pct):g} % od dna {sim['lo']:.6g}")
        else:
            note = "Čaká na nový pád od vrcholu"
        if exit_only_for_active:
            buy = False
        if buy and active:
            buy, block = False, "Token už je nakúpený"
        elif buy and self._sold_on_or_after(coin, candle_ts):
            buy, block = False, "Na tejto sviečke bol predaj"
        signal = "HOLD" if active else ("BUY" if buy else ("BLOCKED" if block else "WAIT"))
        setup = pend or sim["active"]
        result = {**base, "signal": signal, "buy": buy, "buy_zone": "Návrat na dno (Swing Fib)" if buy else "",
                  "block_reason": block, "signal_note": note, "signal_candle_ts": candle_ts,
                  "price": live if live is not None else real[-1]["close"],
                  "entries_filled": 1 if active else 0,
                  "limit_price": pend["px"] if pend and not block else None,
                  "limit_stop": pend["sl"] if pend else None,
                  "setup": _levels(setup) if setup else None,
                  "sf_pending": bool(pend), "sf_falling": sim["dir"] == -1,
                  "sf_limit": pend["px"] if pend else None, "sf_tp": pend["tp"] if pend else None}
        self.last_signal[coin] = result
        return result

    def mark_buy(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0].upper()
        setup = (self.last_signal.get(coin) or {}).get("setup")
        if candle_ts and isinstance(setup, dict):
            self.setups[coin] = dict(setup)   # manual buys (no candle) get no Fib levels
            self._save(coin)
        super().mark_buy(symbol, candle_ts)

    def mark_sell(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0].upper()
        self.setups.pop(coin, None)
        super().mark_sell(symbol, candle_ts)
        self._save(coin)

    def _setup_for(self, position, real: list[dict], tf: str) -> dict | None:
        coin = position.instrument.split("-")[0].upper()
        entry = float(position.average_entry_price)
        stored = self.setups.get(coin)
        if stored and int(stored.get("created_ts") or 0) <= int(position.opened_at_ms) \
                and float(stored["sl"]) < entry:
            return stored
        # Not stored (e.g. the buy was before a redeploy of this feature): the
        # newest setup created before the buy whose stop is under the entry.
        s = self.settings
        chart = heikin_ashi(real) if str(s.candle_type) == "heikin_ashi" else real
        found = [x for x in simulate(real, chart, s, tf)["setups"]
                 if x["created_ts"] < int(position.opened_at_ms) and x["sl"] < entry < x["tp"]]
        return _levels(found[-1]) if found else None

    def exit_decision(self, position, bar_tf: str) -> dict:
        s = self.settings
        entry = float(position.average_entry_price)
        tf = str(bar_tf or "15m")
        tf_ms = TF_MS.get(tf.lower(), 900_000)
        real, forming = self._rows(position.instrument, tf)
        if entry <= 0 or len(real) < 3:
            fallback = entry * (1 - (float(s.sl_pct) + 1) / 100) if entry > 0 else None
            return {"reason": "", "candle_ts": "", "live_stop": fallback, "detail": {"entry": entry}}
        setup = self._setup_for(position, real, tf)
        if setup is None:
            # Bought outside the strategy (e.g. a manual buy): protect it with a stop only.
            stop = entry * (1 - (float(s.sl_pct) + s.buffer_pct(tf)) / 100)
            reason = "STOP_LOSS" if real[-1]["close"] <= stop and real[-1]["ts"] + tf_ms > int(position.opened_at_ms) else ""
            return {"reason": reason, "candle_ts": str(real[-1]["ts"]), "live_stop": stop,
                    "detail": {"entry": entry, "setup": None, "live_stop": stop}}
        tp, sl = float(setup["tp"]), float(setup["sl"])
        opened = int(position.opened_at_ms)
        after = [c for c in real if c["ts"] + tf_ms > opened]
        if forming is not None and forming["ts"] + tf_ms > opened:
            after.append(forming)   # the live candle locks the profit as soon as the target trades
        locked, peak, stop = False, None, sl
        if s.lock_enabled:
            for c in after:
                if not locked and c["high"] >= tp:
                    locked, peak = True, c["high"]
                elif locked:
                    peak = max(peak, c["high"])
            if locked:
                stop = max(tp, peak * (1 - float(s.trail_pct) / 100))
        detail = {"entry": entry, "setup": setup, "target": tp, "initial_stop": sl, "locked": locked,
                  "peak": peak, "live_stop": stop}
        reason = ""
        closed_after = [c for c in real if c["ts"] + tf_ms > opened]
        if closed_after and real[-1]["close"] <= stop:
            reason = "PROFIT_LOCK" if locked else "STOP_LOSS"
        return {"reason": reason, "candle_ts": str(real[-1]["ts"]), "live_stop": stop,
                "live_stop_reason": "PROFIT_LOCK" if locked else "LIVE_STOP",
                "live_take_profit": None if s.lock_enabled else tp, "detail": detail}
