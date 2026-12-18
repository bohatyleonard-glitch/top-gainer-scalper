"""APEX 6.12 RSI 3-zone strategy port for Botko.

Signal generation only: this module never places, cancels, or amends orders.
The RSI/candle/crossover rules below are ported from the supplied APEX 6.12
source. Execution and accounting remain in Botko's independent modules.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any
import time


@dataclass
class Apex612Settings:
    rsi_enabled: bool = True
    rsi_len: int = 14
    rsi_buy1_enabled: bool = True
    rsi_buy1_level: float = 35.0
    rsi_buy2_enabled: bool = True
    rsi_buy2_level: float = 40.0
    rsi_buy3_enabled: bool = True
    rsi_buy3_level: float = 52.0
    rsi_sell_level: float = 70.0
    rsi_only_confirmed: bool = True
    rsi_sell_exit_enabled: bool = True
    candle_type: str = "normal"
    rsi_smooth_enabled: bool = True
    rsi_smooth_type: str = "SMA"
    rsi_smooth_len: int = 3
    require_fresh_buy_after_exit: bool = True
    reentry_cooldown_sec: float = 120.0
    rsi_15m_filter_enabled: bool = True
    # Entry mode A: one BUY per flat-position cycle (lowest crossed zone).
    # Entry mode B: up to one BUY per enabled zone, strictly in order
    # BUY1 -> BUY2 -> BUY3. Entry n is triggered only by a crossover of zone n
    # and only after entry n-1 has a reconciled fill (see mark_buy).
    entry_mode: str = "A"
    # HMA trend filter (owner request): RSI zone BUYs are allowed only while the
    # HMA on the signal candle is rising (green). Exits are never filtered.
    # Off in the pure APEX port; the bot turns it on (main.py / StrategyProfile).
    hma_filter_enabled: bool = False
    hma_filter_len: int = 24
    hma_filter_source: str = "close"

    def validate(self) -> None:
        if not 2 <= int(self.rsi_len) <= 100:
            raise ValueError("RSI length musí byť v rozsahu 2 až 100.")
        if not 1 <= int(self.rsi_smooth_len) <= 30:
            raise ValueError("RSI smoothing length musí byť v rozsahu 1 až 30.")
        if str(self.candle_type).lower() not in {"normal", "heikin_ashi"}:
            raise ValueError("Nepodporovaný typ sviečok.")
        if str(self.rsi_smooth_type).upper() not in {"SMA", "EMA", "RMA"}:
            raise ValueError("Nepodporovaný RSI smoothing.")
        if str(self.entry_mode).upper() not in {"A", "B"}:
            raise ValueError("Režim vstupov musí byť A alebo B.")
        if not 2 <= int(self.hma_filter_len) <= 200:
            raise ValueError("HMA filter: dĺžka musí byť 2 až 200.")
        if str(self.hma_filter_source).lower() not in {"close", "hl2", "hlc3", "ohlc4"}:
            raise ValueError("HMA filter: zdroj musí byť close, hl2, hlc3 alebo ohlc4.")


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if out == out and abs(out) != float("inf") else default
    except (TypeError, ValueError):
        return default


def compute_heikin_ashi_closes(candles: list) -> list[float]:
    out: list[float] = []
    prev_open = prev_close = None
    for candle in candles:
        o, h, low, close = (_f(candle[i]) for i in (1, 2, 3, 4))
        ha_close = (o + h + low + close) / 4.0
        ha_open = (o + close) / 2.0 if prev_open is None else (prev_open + prev_close) / 2.0
        out.append(ha_close)
        prev_open, prev_close = ha_open, ha_close
    return out


def compute_tradingview_rsi_series(closes: list[float], length: int) -> list[float | None]:
    n = len(closes)
    values: list[float | None] = [None] * n
    if n <= length or length < 2:
        return values
    gains, losses = [0.0] * n, [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        elif diff < 0:
            losses[i] = -diff
    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length
    values[length] = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
    alpha = 1.0 / length
    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gains[i]) * alpha
        avg_loss = (avg_loss * (length - 1) + losses[i]) * alpha
        values[i] = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
    return values


def smooth_rsi_series(values: list[float | None], smooth_type: str = "EMA", smooth_len: int = 3) -> list[float | None]:
    n = len(values)
    length = max(1, min(30, int(smooth_len)))
    if length <= 1 or n == 0:
        return list(values)
    mode = str(smooth_type or "EMA").upper().strip()
    out: list[float | None] = [None] * n
    first = next((i for i, v in enumerate(values) if v is not None), None)
    if first is None:
        return out
    if mode == "SMA":
        for i in range(first + length - 1, n):
            window = [values[j] for j in range(i - length + 1, i + 1) if values[j] is not None]
            if len(window) == length:
                out[i] = sum(window) / length
        return out
    alpha = (1.0 / length) if mode == "RMA" else (2.0 / (length + 1.0))
    valid = [(i, float(values[i])) for i in range(first, n) if values[i] is not None]
    if len(valid) < length:
        return out
    init_idx, _ = valid[length - 1]
    acc = sum(v for _, v in valid[:length]) / length
    out[init_idx] = acc
    for idx, value in valid[length:]:
        acc = alpha * value + (1.0 - alpha) * acc
        out[idx] = acc
    return out


class Apex612Strategy:
    """Stateful APEX RSI signal evaluator with an injected public candle reader."""

    STRATEGY_NAME = "APEX_612_RSI_3ZONES"
    STRATEGY_ORDER_CLIENT_ID_PREFIX = "BKS"

    def __init__(self, candle_reader: Callable[[str, str, int], dict], settings: Apex612Settings | None = None, state_store=None):
        self.candle_reader = candle_reader
        self.settings = settings or Apex612Settings()
        self.clock: Callable[[], float] = time.time   # replaced by the candle clock in backtests
        self.last_trade_time: dict[str, float] = {}
        self.last_buy_candle: dict[str, str] = {}
        self.last_sell_candle: dict[str, str] = {}
        self.awaiting_fresh_buy: dict[str, bool] = {}
        self.rsi_was_below_buy: dict[str, bool] = {}
        self.active_positions: set[str] = set()
        self.entries_filled: dict[str, int] = {}
        self.last_signal: dict[str, dict] = {}
        self.state_store = state_store
        # Optional callable(instrument, Decimal quantity) -> True when the
        # remaining quantity is untradeable dust. Dust does not keep a coin active.
        self.dust_checker: Callable[[str, Any], bool] | None = None
        self._restore_persistent_state()

    def _restore_persistent_state(self) -> None:
        """Restore cooldown/fresh-signal gates; rebuild positions from strategy-owned OKX fills."""
        if self.state_store is None:
            return
        loader = getattr(self.state_store, "load_strategy_states", None)
        if callable(loader):
            for coin, state in loader(self.STRATEGY_NAME).items():
                raw_trade_time = state.get("last_trade_time")
                if raw_trade_time is not None:
                    try:
                        self.last_trade_time[coin] = float(raw_trade_time)
                    except (TypeError, ValueError):
                        pass
                if state.get("last_buy_candle"):
                    self.last_buy_candle[coin] = str(state["last_buy_candle"])
                if state.get("last_sell_candle"):
                    self.last_sell_candle[coin] = str(state["last_sell_candle"])
                self.awaiting_fresh_buy[coin] = bool(state.get("awaiting_fresh_buy", False))
                self.rsi_was_below_buy[coin] = bool(state.get("rsi_was_below_buy", False))
                try:
                    self.entries_filled[coin] = max(0, int(state.get("entries_filled") or 0))
                except (TypeError, ValueError):
                    self.entries_filled[coin] = 0
        self.refresh_active_positions()

    def _persist_coin_state(self, coin: str) -> None:
        if self.state_store is None:
            return
        saver = getattr(self.state_store, "save_strategy_state", None)
        if not callable(saver):
            return
        saver(self.STRATEGY_NAME, coin, {
            "last_trade_time": self.last_trade_time.get(coin),
            "last_buy_candle": self.last_buy_candle.get(coin, ""),
            "last_sell_candle": self.last_sell_candle.get(coin, ""),
            "awaiting_fresh_buy": bool(self.awaiting_fresh_buy.get(coin, False)),
            "rsi_was_below_buy": bool(self.rsi_was_below_buy.get(coin, False)),
            "entries_filled": int(self.entries_filled.get(coin, 0)),
        })

    def refresh_active_positions(self) -> None:
        """Rebuild open positions only from reconciled fills carrying the BKS prefix."""
        if self.state_store is None:
            return
        reader = getattr(self.state_store, "list_strategy_fill_balances", None)
        if not callable(reader):
            return
        balances = reader(self.STRATEGY_ORDER_CLIENT_ID_PREFIX)
        from decimal import Decimal, InvalidOperation
        active = set()
        for instrument, quantity in balances.items():
            try:
                amount = Decimal(str(quantity))
            except (InvalidOperation, TypeError, ValueError):
                raise ValueError(f"Invalid persisted strategy position for {instrument}")
            if not amount.is_finite():
                raise ValueError(f"Invalid persisted strategy position for {instrument}")
            if amount > 0:
                if self.dust_checker is not None and self.dust_checker(str(instrument).upper(), amount):
                    continue
                active.add(str(instrument).split("-")[0].upper())
        self.active_positions = active

    def _rsi(self, closes: list[float]) -> list[float | None]:
        raw = compute_tradingview_rsi_series(closes, int(self.settings.rsi_len))
        if self.settings.rsi_smooth_enabled:
            return smooth_rsi_series(raw, self.settings.rsi_smooth_type, self.settings.rsi_smooth_len)
        return raw

    def _candles(self, symbol: str, tf: str) -> list:
        response = self.candle_reader(symbol, tf, 300)
        if response.get("code") != "0" or not response.get("data"):
            return []
        return list(reversed(response["data"]))

    def evaluate(self, symbol: str, bar_tf: str = "15m", *, exit_only_for_active: bool = False) -> dict:
        self.settings.validate()
        coin = symbol.split("-")[0]
        tf = str(bar_tf or "15m").lower().strip()
        s = self.settings
        min_needed = max(35, int(s.rsi_len) + 20)
        candles = self._candles(symbol, tf)
        if len(candles) < min_needed:
            return self._result(symbol, "NO_DATA", "CHYBA DAT", reason="Nedostatok sviečok pre RSI")
        if s.rsi_only_confirmed:
            # OKX confirm="1" is authoritative: include every closed candle,
            # even when the newest returned row is already marked confirmed.
            # An open candle (confirm="0") is excluded without positional slicing.
            eval_candles = [
                c for c in candles
                if len(c) > 8 and str(c[8]) == "1"
            ]
            if len(eval_candles) < min_needed:
                return self._result(
                    symbol,
                    "NO_DATA",
                    "Nedostatok potvrdených sviečok pre RSI",
                    reason="Nedostatok potvrdených sviečok",
                    price=_f(candles[-1][4]),
                )
        else:
            eval_candles = candles
        # The displayed/execution reference price must belong to the same candle
        # that produced the RSI signal. Never pair a confirmed-candle signal with
        # the close of a still-forming candle.
        current_price = _f(eval_candles[-1][4]) if eval_candles else _f(candles[-1][4])
        closes = compute_heikin_ashi_closes(eval_candles) if s.candle_type == "heikin_ashi" else [_f(c[4]) for c in eval_candles]
        rsi = self._rsi(closes)
        curr = rsi[-1] if rsi else None
        prev = rsi[-2] if len(rsi) > 1 else None
        candle_ts = str(eval_candles[-1][0]) if eval_candles else ""
        if curr is None or prev is None:
            return self._result(symbol, "WAIT", "Nedostatok dát pre RSI", price=current_price, rsi=curr, candle_ts=candle_ts)
        zones = []
        if s.rsi_buy1_enabled:
            zones.append(("BUY1", float(s.rsi_buy1_level)))
        if s.rsi_buy2_enabled:
            zones.append(("BUY2", float(s.rsi_buy2_level)))
        if s.rsi_buy3_enabled:
            zones.append(("BUY3", float(s.rsi_buy3_level)))
        zones.sort(key=lambda x: x[1])
        crossed = [(name, level) for name, level in zones if prev <= level and curr > level]
        matched = crossed[0] if crossed else ("", 0.0)
        sell_cross = prev >= float(s.rsi_sell_level) and curr < float(s.rsi_sell_level)
        # Only candles that closed AFTER the last sell may re-arm or trigger a new BUY;
        # the crossing that existed before the sell must never buy again.
        last_sell = self.last_sell_candle.get(coin, "")
        try:
            after_sell = not last_sell or int(candle_ts) > int(last_sell)
        except (TypeError, ValueError):
            after_sell = candle_ts != last_sell
        if after_sell and zones and (curr <= max(x[1] for x in zones) or prev <= max(x[1] for x in zones)):
            self.rsi_was_below_buy[coin] = True
        cooldown = max(0.0, float(s.reentry_cooldown_sec))
        since = self.clock() - self.last_trade_time.get(coin, 0.0)
        buy = False
        block = ""
        if not s.rsi_enabled:
            block = "RSI indikátor vypnutý"
        elif not zones:
            block = "Všetky 3 BUY hladiny sú vypnuté"
        elif crossed:
            mode_b = str(s.entry_mode).upper() == "B"
            active = coin in self.active_positions
            if active and not mode_b:
                block = "Token už je nakúpený"
            elif active:
                filled = int(self.entries_filled.get(coin, 0))
                if filled >= len(zones):
                    block = "Režim B: všetky BUY stupne sú už nakúpené"
                elif zones[filled] not in crossed:
                    block = f"Režim B: čakám na pretnutie {zones[filled][0]}"
                elif self.last_buy_candle.get(coin) == candle_ts:
                    block = "Na tejto sviečke už bol BUY"
                elif since < cooldown:
                    block = f"Pauza po obchode ({int(cooldown - since)}s)"
                else:
                    matched = zones[filled]
                    buy = True
            elif not after_sell:
                block = "Po predaji čakám na novú sviečku a nový BUY signál"
            elif mode_b and zones[0] not in crossed:
                block = f"Režim B: prvý nákup iba pri pretnutí {zones[0][0]}"
            elif self.last_buy_candle.get(coin) == candle_ts:
                block = "Čakám na nový RSI BUY signál po predaji"
            elif s.require_fresh_buy_after_exit and self.awaiting_fresh_buy.get(coin, False):
                # The gate is consumed in mark_buy() after a reconciled fill,
                # never by a signal that did not become a filled order.
                if self.rsi_was_below_buy.get(coin, False) and since >= cooldown:
                    buy = True
                else:
                    block = "Po predaji čakám na pokles RSI pod BUY hladinu a nový BUY"
            elif since < cooldown:
                block = f"Pauza po obchode ({int(cooldown - since)}s)"
            else:
                buy = True
        hma_info: dict = {}
        if s.hma_filter_enabled:
            hma_info = self._hma_filter(eval_candles)
            if buy and not hma_info.get("hma_rising"):
                buy = False
                block = ("HMA filter: HMA je červená – nákup zakázaný" if hma_info.get("hma_rising") is False
                         else "HMA filter: nedostatok dát pre HMA")
        if buy and s.rsi_15m_filter_enabled and tf in {"3m", "5m", "8m", "10m"}:
            c15 = self._candles(symbol, "15m")
            if s.rsi_only_confirmed:
                c15_eval = [
                    c for c in c15
                    if len(c) > 8 and str(c[8]) == "1"
                ]
            else:
                c15_eval = c15

            if len(c15_eval) < min_needed:
                buy, block = False, "Chýbajú potvrdené 15M dáta pre filter"
            else:
                closes15 = (
                    compute_heikin_ashi_closes(c15_eval)
                    if s.candle_type == "heikin_ashi"
                    else [_f(c[4]) for c in c15_eval]
                )
                r15 = self._rsi(closes15)
                live15 = r15[-1] if r15 else None
                if live15 is None or live15 < matched[1]:
                    buy, block = False, f"15M RSI {live15 if live15 is not None else 'N/A'} < {matched[1]:.0f}"

        sell = bool(
            s.rsi_enabled
            and s.rsi_sell_exit_enabled
            and coin in self.active_positions
            and sell_cross
            and self.last_sell_candle.get(coin) != candle_ts
        )
        if coin in self.active_positions:
            if sell:
                buy = False
                signal = "SELL"
            elif buy and not exit_only_for_active:
                signal = "BUY"
            else:
                buy = False
                signal = "HOLD"
        elif buy and not exit_only_for_active:
            signal = "BUY"
        elif block:
            signal = "BLOCKED"
        else:
            signal = "WAIT"
        note = f"[{'HA' if s.candle_type == 'heikin_ashi' else 'NORM'}] RSI({s.rsi_len}) {curr:.2f} (pred {prev:.2f}) | BUY>{'/'.join(f'{v:.0f}' for _, v in zones) or 'OFF'} / SELL<{s.rsi_sell_level:.0f}"
        if hma_info.get("hma_rising") is not None:
            note += f" | HMA({s.hma_filter_len}) {'ZELENÁ' if hma_info['hma_rising'] else 'ČERVENÁ'}"
        result = {
            "symbol": symbol,
            "signal": signal,
            "buy": bool(buy and not exit_only_for_active),
            "buy_zone": f"{matched[0]} ({matched[1]:.0f})" if matched[0] else "",
            "sell": sell,
            "sell_reason": f"RSI SELL (pretnutie {s.rsi_sell_level:.1f} zhora nadol)" if sell else "",
            "block_reason": block,
            "signal_note": note,
            "signal_candle_ts": candle_ts,
            "price": current_price,
            "rsi": curr,
            "rsi_previous": prev,
            "timeframe": tf,
            "entry_mode": str(s.entry_mode).upper(),
            "entries_filled": int(self.entries_filled.get(coin, 0)) if coin in self.active_positions else 0,
            "strategy": "APEX 6.12 RSI 3 ZONES",
            **hma_info,
        }
        self.last_signal[coin] = result
        self._persist_coin_state(coin)
        return result

    def _hma_filter(self, eval_candles: list) -> dict:
        """HMA colour on the RSI signal candle (same candles as RSI: normal or HA)."""
        from botko_engine.strategy.indicators import heikin_ashi, parse_okx_candles
        from botko_engine.strategy.trend import hma_state

        s = self.settings
        candles = parse_okx_candles(eval_candles)
        if s.candle_type == "heikin_ashi":
            candles = heikin_ashi(candles)
        try:
            state = hma_state(candles, int(s.hma_filter_len), str(s.hma_filter_source).lower())
        except ValueError:
            state = {"ready": False}
        if not state.get("ready"):
            return {"hma_rising": None, "hma_value": None}
        return {"hma_rising": bool(state["rising"]), "hma_value": state["value"]}

    def mark_buy(self, symbol: str, candle_ts: str = "") -> None:
        """Record a BUY only after its OKX fills have been reconciled and stored."""
        coin = symbol.split("-")[0].upper()
        was_active = coin in self.active_positions
        self.last_trade_time[coin] = self.clock()
        if candle_ts:
            self.last_buy_candle[coin] = candle_ts
        # A filled BUY consumes the post-exit fresh-signal gate.
        self.awaiting_fresh_buy[coin] = False
        self.rsi_was_below_buy[coin] = False
        self.entries_filled[coin] = (int(self.entries_filled.get(coin, 0)) if was_active else 0) + 1
        if self.state_store is None:
            # In isolated unit tests without persistence, retain the explicit state transition.
            self.active_positions.add(coin)
        else:
            self.refresh_active_positions()
        self._persist_coin_state(coin)

    def mark_sell(self, symbol: str, candle_ts: str = "") -> None:
        """Record a SELL only after its OKX fills have been reconciled and stored."""
        coin = symbol.split("-")[0].upper()
        self.last_trade_time[coin] = self.clock()
        # A manual / live-stop sell has no candle: use the newest evaluated one.
        candle_ts = candle_ts or str((self.last_signal.get(coin) or self.last_signal.get(symbol.split("-")[0]) or {})
                                     .get("signal_candle_ts") or "")
        if candle_ts:
            self.last_sell_candle[coin] = candle_ts
        self.awaiting_fresh_buy[coin] = bool(self.settings.require_fresh_buy_after_exit)
        self.rsi_was_below_buy[coin] = False
        if self.state_store is None:
            self.active_positions.discard(coin)
        else:
            self.refresh_active_positions()
        if coin not in self.active_positions:
            self.entries_filled[coin] = 0
        self._persist_coin_state(coin)

    def _result(self, symbol: str, signal: str, note: str, **extra) -> dict:
        result = {
            "symbol": symbol,
            "signal": signal,
            "buy": False,
            "buy_zone": "",
            "sell": False,
            "sell_reason": "",
            "block_reason": extra.pop("reason", ""),
            "signal_note": note,
            "signal_candle_ts": extra.pop("candle_ts", ""),
            "strategy": "APEX 6.12 RSI 3 ZONES",
            **extra,
        }
        self.last_signal[symbol.split("-")[0]] = result
        return result
