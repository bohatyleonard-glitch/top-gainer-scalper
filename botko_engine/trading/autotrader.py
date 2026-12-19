"""Automated OKX DEMO trading loop: APEX signals -> guarded orders -> reconciled fills.

Safety model (every point fails closed):

* Runs only when BOTH environment switches BOTKO_ORDER_EXECUTION_ENABLED=1 and
  BOTKO_AUTO_TRADING_ENABLED=1 are set AND the persisted dashboard switch
  ``auto_trading_enabled`` is "1". The dashboard switch is the kill switch.
* DEMO only: every order goes through OrderService -> OKXClient, which refuse
  anything but OKX EEA DEMO SPOT/USDC.
* At most one order is in flight at any time. The next order is sent only
  after the previous one is reconciled with OKX (RESOLVED or REJECTED).
* Strategy state (mark_buy / mark_sell) changes only after OKX fills are
  reconciled into the SQLite ledger, never on a signal alone.
* At most one BUY attempt per instrument and signal candle, persisted before
  the POST, so a restart or error can never repeat the same BUY.
* Only strategy-owned (BKS) positions are managed. Manual (BKO) and external
  holdings are never sold by the auto-trader.
* Repeated cycle errors, an exhausted exit or an inconsistent ledger halt the
  engine (the persisted switch is turned off) and record the reason.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import os
import threading
import time
from typing import Any, Callable

from botko_engine.exchanges.okx_client import OKXError
from botko_engine.orders.service import OrderOutcomeUnknown

STATE_NAMESPACE = "BOTKO_AUTOTRADER_V1"
PENDING_KEY = "__PENDING__"
ENGINE_KEY = "__ENGINE__"
SETTING_ENABLED = "auto_trading_enabled"
SETTING_PAUSED = "auto_buy_paused"
ENABLE_CONFIRMATION = "BOTKO_DEMO_AUTOTRADING_ON"

# OKX bar names. Lower-case hour bars are not valid OKX values.
TIMEFRAME_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
                     "45m": 2700, "1H": 3600, "2H": 7200, "4H": 14400}   # 45m = 3 x 15m (Swing Fib)
HUNDRED = Decimal("100")
STRATEGIES = ("APEX_RSI", "VOLUME_FIB", "PSAR", "HMA", "TREND_PULLBACK", "T3", "SWING_FIB")
STRATEGY_LABELS = {"APEX_RSI": "RSI 3 zóny (APEX)", "VOLUME_FIB": "Objem + Fibonacci",
                   "PSAR": "Parabolic SAR", "HMA": "HMA trend", "TREND_PULLBACK": "Trend + spätný pokles",
                   "T3": "T3 Bjorgum", "SWING_FIB": "Swing Fib 45"}
REASON_LABELS = {
    "STOP_LOSS": "stop-loss", "LIVE_STOP": "stop-loss (medzi sviečkami)", "RSI_SELL": "RSI predaj",
    "TAKE_PROFIT": "take-profit", "TRAILING_STOP": "posuvný stop", "TRAILING_TP": "sledovanie zisku (TTP)",
    "BE_STOP": "stop na nákupnej cene (BE)", "HA_EXIT": "červené HA sviečky", "FIB_STOP": "Fib stop",
    "ATR_STOP": "ATR stop", "SAR_RED": "SAR sa otočil na červený", "HMA_RED": "HMA sa otočila na červenú",
    "HMA_RED_LIVE": "HMA sa otočila na červenú (živá sviečka)", "T3_RED": "T3 sa otočila na červenú",
    "T3_RED_LIVE": "T3 sa otočila na červenú (živá sviečka)",
    "TREND_END": "trend na vyššom timeframe skončil",
    "PROFIT_LOCK": "uzamknutý zisk na Fib cieli (posuvný stop)",
    "MANUAL_SELL": "ručný predaj", "MANUAL_BUY": "ručný nákup",
}
ZERO = Decimal("0")


def okx_bar(timeframe: str) -> str:
    """Normalize a timeframe to the exact OKX bar string (1h -> 1H)."""
    value = str(timeframe or "").strip()
    if value[-1:].lower() == "h":
        return value[:-1] + "H"
    return value.lower()


def _decimal(value: Any, name: str, *, positive: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Neplatná hodnota {name}.") from exc
    if not result.is_finite() or (result <= 0 if positive else result < 0):
        raise ValueError(f"Neplatná hodnota {name}.")
    return result


EMPTY_DEMO_BOOK = ("DEMO burza nemá pre tento pár žiadne ponuky na predaj – objednávka by sa nevyplnila. "
                   "Nákup preskočený.")


def _floor(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def env_flag(name: str) -> bool:
    return os.getenv(name, "0").strip() == "1"


@dataclass(frozen=True)
class AutoTraderConfig:
    instruments: tuple[str, ...] = ()
    timeframe: str = "15m"
    order_usdc: Decimal = Decimal("50")
    max_slippage_pct: Decimal = Decimal("0.5")
    max_exit_attempts: int = 10
    max_consecutive_errors: int = 5
    dust_value_usdc: Decimal = Decimal("1")
    max_parallel_trades: int = 3
    strategy: str = "APEX_RSI"

    def validate(self) -> None:
        if not self.instruments:
            raise ValueError("BOTKO_AUTO_INSTRUMENTS je prázdne; auto-trading nemá čo obchodovať.")
        if len(self.instruments) > 20:
            raise ValueError("BOTKO_AUTO_INSTRUMENTS môže obsahovať najviac 20 párov.")
        for instrument in self.instruments:
            if not instrument.endswith("-USDC") or instrument.count("-") != 1:
                raise ValueError(f"Auto-trading povoľuje iba SPOT/USDC páry, nie {instrument}.")
        if self.timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Nepodporovaný timeframe {self.timeframe}.")
        _decimal(self.order_usdc, "BOTKO_AUTO_ORDER_USDC")
        slippage = _decimal(self.max_slippage_pct, "BOTKO_AUTO_MAX_SLIPPAGE_PCT")
        if slippage > Decimal("5"):
            raise ValueError("BOTKO_AUTO_MAX_SLIPPAGE_PCT nesmie presiahnuť 5 %.")
        if not 1 <= int(self.max_exit_attempts) <= 100:
            raise ValueError("max_exit_attempts musí byť 1 až 100.")
        if not 1 <= int(self.max_consecutive_errors) <= 100:
            raise ValueError("max_consecutive_errors musí byť 1 až 100.")
        _decimal(self.dust_value_usdc, "BOTKO_DUST_USDC", positive=False)
        if str(self.strategy) not in STRATEGIES:
            raise ValueError(f"Neznáma stratégia {self.strategy}.")
        if not 1 <= int(self.max_parallel_trades) <= 5:
            raise ValueError("Počet paralelných obchodov musí byť 1 až 5.")

    @classmethod
    def from_env(cls) -> "AutoTraderConfig":
        raw = os.getenv("BOTKO_AUTO_INSTRUMENTS", "")
        instruments = tuple(dict.fromkeys(
            item.strip().upper() for item in raw.split(",") if item.strip()
        ))
        return cls(
            instruments=instruments,
            timeframe=okx_bar(os.getenv("BOTKO_AUTO_TIMEFRAME", "15m")),
            order_usdc=Decimal(os.getenv("BOTKO_AUTO_ORDER_USDC", "50").strip() or "50"),
            max_slippage_pct=Decimal(os.getenv("BOTKO_AUTO_MAX_SLIPPAGE_PCT", "0.5").strip() or "0.5"),
            dust_value_usdc=Decimal(os.getenv("BOTKO_DUST_USDC", "1").strip() or "1"),
            max_parallel_trades=int(os.getenv("BOTKO_AUTO_MAX_PARALLEL", "3").strip() or "3"),
            strategy=os.getenv("BOTKO_AUTO_STRATEGY", "APEX_RSI").strip().upper() or "APEX_RSI",
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "instruments": list(self.instruments), "timeframe": self.timeframe,
            "order_usdc": format(Decimal(self.order_usdc), "f"),
            "max_slippage_pct": format(Decimal(self.max_slippage_pct), "f"),
            "max_exit_attempts": int(self.max_exit_attempts),
            "max_consecutive_errors": int(self.max_consecutive_errors),
            "dust_value_usdc": format(Decimal(self.dust_value_usdc), "f"),
            "max_parallel_trades": int(self.max_parallel_trades),
            "strategy": str(self.strategy),
        }


class AutoTrader:
    """One instance per process. ``run_cycle`` is synchronous; call it from a thread."""

    def __init__(self, *, okx, store, order_service, strategy, position_manager, exit_manager,
                 config: AutoTraderConfig, clock: Callable[[], float] = time.time,
                 env_reader: Callable[[str], bool] = env_flag, volume_fib=None,
                 extra_strategies: dict | None = None):
        if position_manager.prefixes != ("BKS",):
            raise ValueError("Auto-trader smie spravovať iba strategické BKS pozície.")
        self.okx = okx
        self.store = store
        self.orders = order_service
        self.strategies = {"APEX_RSI": strategy}
        if volume_fib is not None:
            self.strategies["VOLUME_FIB"] = volume_fib
        self.notifier: Callable[[str], Any] | None = None   # e.g. TelegramNotifier.notify
        for key, item in (extra_strategies or {}).items():
            if key not in STRATEGIES or key == "APEX_RSI":
                raise ValueError(f"Neznáma stratégia {key}.")
            self.strategies[key] = item
        self.positions = position_manager
        self.exits = exit_manager
        self.config = config
        self.clock = clock
        self.env_reader = env_reader
        self._cycle_lock = threading.Lock()
        from botko_engine.strategy.market_filter import MarketFilter
        self.market_filter = MarketFilter(clock=lambda: self.clock())
        from botko_engine.strategy.chop_filter import ChopFilterSettings
        self.chop_filter = ChopFilterSettings()
        self._rules_cache: dict[str, tuple[float, dict]] = {}
        self.last_status: dict[str, Any] = {"state": "starting"}
        self.last_scan: dict[str, Any] = {"updated_at_ms": None, "rows": []}
        for item in self.strategies.values():
            item.dust_checker = self.is_dust
            try:
                item.refresh_active_positions()
            except Exception:
                # The cycle reports ledger errors; construction must not crash startup.
                pass

    @property
    def strategy(self):
        """The strategy the bot trades with now (chosen in the strategy profile)."""
        return self.strategies.get(str(self.config.strategy)) or self.strategies["APEX_RSI"]

    @property
    def apex(self):
        return self.strategies["APEX_RSI"]

    # ------------------------------------------------------------------ state
    def _states(self) -> dict[str, dict]:
        return self.store.load_strategy_states(STATE_NAMESPACE)

    def _save(self, key: str, value: dict) -> None:
        self.store.save_strategy_state(STATE_NAMESPACE, key, value, int(self.clock() * 1000))

    def env_allows(self) -> bool:
        return self.env_reader("BOTKO_ORDER_EXECUTION_ENABLED") and self.env_reader("BOTKO_AUTO_TRADING_ENABLED")

    def switch_on(self) -> bool:
        return self.store.get_engine_settings().get(SETTING_ENABLED, "0") == "1"

    def _notify(self, text: str) -> None:
        """Best effort: a notification problem must never affect trading."""
        if self.notifier is None:
            return
        try:
            self.notifier(text)
        except Exception:
            pass

    def _fill_summary(self, instrument: str, order_id: str) -> dict | None:
        rows = self.store.get_fills_for_order(instrument, order_id) if order_id else []
        qty = sum((Decimal(str(r.get("quantity") or "0")) for r in rows), ZERO)
        if qty <= 0:
            return None
        value = sum((Decimal(str(r.get("quantity") or "0")) * Decimal(str(r.get("price") or "0")) for r in rows), ZERO)
        return {"qty": qty, "avg": value / qty, "value": value, "fills": len(rows)}

    def enable(self) -> None:
        if not self.env_allows():
            raise PermissionError(
                "Auto-trading je zablokovaný prostredím: nastav BOTKO_ORDER_EXECUTION_ENABLED=1 "
                "a BOTKO_AUTO_TRADING_ENABLED=1."
            )
        self.config.validate()
        now_ms = int(self.clock() * 1000)
        self._save(ENGINE_KEY, {"halted_reason": "", "consecutive_errors": 0, "enabled_at_ms": now_ms})
        self.store.save_engine_settings({SETTING_ENABLED: "1"}, now_ms)
        self._notify("▶️ Auto obchodovanie ZAPNUTÉ (DEMO)\n" + STRATEGY_LABELS.get(str(self.config.strategy), "")
                     + f" · {self.config.timeframe} · {self.config.order_usdc} USDC na nákup")

    def disable(self, reason: str = "Vypnuté manuálne.") -> None:
        now_ms = int(self.clock() * 1000)
        self.store.save_engine_settings({SETTING_ENABLED: "0"}, now_ms)
        engine = self._states().get(ENGINE_KEY, {})
        engine.update({"disabled_reason": reason, "disabled_at_ms": now_ms})
        self._save(ENGINE_KEY, engine)
        self._notify(f"⏸ Auto obchodovanie VYPNUTÉ (DEMO)\n{reason}")

    def paused(self) -> bool:
        """Pause = no new automatic BUYs; open positions are still guarded and sold."""
        return str(self.store.get_engine_settings().get(SETTING_PAUSED) or "0") == "1"

    def set_paused(self, paused: bool) -> None:
        if paused == self.paused():
            return
        self.store.save_engine_settings({SETTING_PAUSED: "1" if paused else "0"}, int(self.clock() * 1000))
        self._notify("⏸ PAUZA (DEMO)\nBot nekupuje nič nové. Otvorené pozície ďalej stráži a predá podľa stratégie."
                     if paused else "▶️ PAUZA SKONČILA (DEMO)\nBot znova nakupuje podľa stratégie.")

    def halt(self, reason: str) -> None:
        now_ms = int(self.clock() * 1000)
        self.store.save_engine_settings({SETTING_ENABLED: "0"}, now_ms)
        engine = self._states().get(ENGINE_KEY, {})
        engine.update({"halted_reason": reason, "halted_at_ms": now_ms})
        self._save(ENGINE_KEY, engine)
        self._notify(f"🛑 BOT ZASTAVENÝ bezpečnostnou poistkou (DEMO)\n{reason}\nSkontroluj dashboard a zapni ho znova.")

    def apply_profile(self, profile) -> None:
        """Swap in an owner-edited StrategyProfile between cycles, never during one."""
        if not self._cycle_lock.acquire(timeout=30):
            raise RuntimeError("Bot práve vyhodnocuje trh; skús uložiť o chvíľu.")
        try:
            config = profile.autotrader_config(self.config)
            config.validate()
            if config.strategy not in self.strategies:
                raise ValueError("Táto stratégia nie je v bote dostupná.")
            apex = profile.apex_settings(self.apex.settings)
            exits = profile.exit_settings()
            market_filter = profile.market_filter_settings()
            chop_filter = profile.chop_filter_settings()
            volume_fib = profile.volume_fib_settings() if "VOLUME_FIB" in self.strategies else None
            others = {key: getattr(profile, method)() for key, method in
                      (("PSAR", "psar_settings"), ("HMA", "hma_settings"),
                       ("TREND_PULLBACK", "trend_pullback_settings"), ("T3", "t3_settings"),
                       ("SWING_FIB", "swing_fib_settings"))
                      if key in self.strategies}
            # Switching the strategy is allowed with open positions: they are then
            # protected and sold by the new strategy's exit rules. Only an order in
            # flight blocks it (its fill must be booked to the strategy that sent it).
            if config.strategy != self.config.strategy and self.has_order_in_flight():
                raise ValueError("Stratégiu nejde prepnúť, kým sa vybavuje objednávka. Skús o 20 sekúnd.")
            locked = []
            if config.timeframe != self.config.timeframe:
                locked.append("timeframe")
            if config.strategy == "APEX_RSI" and apex.entry_mode != str(self.apex.settings.entry_mode).upper():
                locked.append("režim vstupov")
            if locked and self.has_open_strategy_exposure():
                raise ValueError(
                    f"Zmenu ({', '.join(locked)}) nejde uložiť, kým má bot otvorenú pozíciu alebo "
                    "objednávku. Počkaj na predaj alebo zmeň iba ostatné nastavenia."
                )
            self.config = config
            self.apex.settings = apex
            if volume_fib is not None:
                self.strategies["VOLUME_FIB"].settings = volume_fib
            for key, settings in others.items():
                self.strategies[key].settings = settings
            self.exits.settings = exits
            self.market_filter.settings = market_filter
            self.chop_filter = chop_filter
        finally:
            self._cycle_lock.release()

    def scan_market(self, instruments) -> dict[str, Any]:
        """Read-only scanner: APEX state of every pair on LIVE market data. Never orders."""
        if not self._cycle_lock.acquire(timeout=15):
            return self.last_scan
        try:
            started = int(self.clock() * 1000)
            settings = self.apex.settings
            is_apex = self.config.strategy == "APEX_RSI"
            zones = [{"name": f"BUY{n}", "level": float(getattr(settings, f"rsi_buy{n}_level"))}
                     for n in (1, 2, 3) if is_apex and getattr(settings, f"rsi_buy{n}_enabled")]
            try:
                # Unsellable remainders (fee rounding dust) are not positions.
                positions = {p.instrument: p for p in self.positions.list_open_positions()
                             if not self.is_dust(p.instrument, p.quantity)}
            except ValueError:
                positions = {}
            rows = []
            # One OKX candle download per pair and timeframe, shared by all strategies.
            cache: dict[tuple, Any] = {}
            originals = {key: item.candle_reader for key, item in self.strategies.items()
                         if hasattr(item, "candle_reader")}

            def cached_reader(original):
                def read(inst, bar, limit):
                    key = (str(inst).upper(), str(bar).lower(), int(limit))
                    if key not in cache:
                        cache[key] = original(inst, bar, limit)
                    return cache[key]
                return read

            for key, original in originals.items():
                self.strategies[key].candle_reader = cached_reader(original)
            for key, item in self.strategies.items():
                if key != str(self.config.strategy):
                    try:
                        item.refresh_active_positions()   # inactive strategies see the bot's holdings too
                    except Exception:
                        pass
            books = self._scan_books()
            try:
                for instrument in sorted(dict.fromkeys(str(i).upper() for i in instruments)):
                    row = self._scan_row(instrument, positions)
                    row["book"] = self._book_gap(books, instrument)
                    rows.append(row)
            finally:
                for key, original in originals.items():
                    self.strategies[key].candle_reader = original
            self.last_scan = {
                "updated_at_ms": started, "timeframe": self.config.timeframe,
                "candle_type": (str(settings.candle_type) if is_apex else
                                str(getattr(self.strategy.settings, "candle_type", "heikin_ashi"))),
                "hma_filter": ({"enabled": bool(settings.hma_filter_enabled), "length": int(settings.hma_filter_len)}
                               if is_apex else None),
                "strategy": str(self.config.strategy),
                "strategy_label": STRATEGY_LABELS.get(str(self.config.strategy), ""),
                "strategies": [{"key": key, "label": STRATEGY_LABELS.get(key, key)} for key in self.strategies],
                "zones": zones, "sell_level": float(settings.rsi_sell_level),
                "sell_enabled": bool(settings.rsi_sell_exit_enabled), "rows": rows,
                "max_parallel_trades": self.effective_parallel(),
                "open_auto_positions": sum(1 for r in rows if r.get("position")),
                "max_slippage_pct": format(Decimal(self.config.max_slippage_pct), "f"),
            }
            return self.last_scan
        finally:
            self._cycle_lock.release()

    def _scan_books(self) -> dict[str, dict]:
        """LIVE and DEMO SPOT tickers, two requests per scan. Empty when unavailable."""
        books: dict[str, dict] = {}
        reader = getattr(self.okx, "get_spot_tickers", None)
        if reader is None:
            return books
        for name, demo in (("live", False), ("demo", True)):
            try:
                rows = reader(demo=demo).get("data") or []
            except Exception:
                rows = []
            books[name] = {str(r.get("instId") or "").upper(): r for r in rows}
        return books

    @staticmethod
    def _has_offers(row: dict | None) -> bool:
        try:
            return bool(row) and Decimal(str(row.get("askPx") or "0")) > 0 and Decimal(str(row.get("bidPx") or "0")) > 0
        except (InvalidOperation, ValueError):
            return False

    def _book_gap(self, books: dict, instrument: str) -> dict | None:
        """How far the DEMO book (where orders fill) is from the LIVE market (signals).

        buy_gap_pct: DEMO ask vs LIVE ask (+ = a BUY pays more than LIVE).
        sell_gap_pct: DEMO bid vs LIVE bid (- = a SELL gets less than LIVE).
        ok: both inside the max slippage, so DEMO fills match the LIVE chart.
        """
        live = (books.get("live") or {}).get(instrument)
        demo = (books.get("demo") or {}).get(instrument)
        if not live:
            return None
        if books.get("demo") and not self._has_offers(demo):
            # DEMO tickers were read, but this pair has an empty DEMO book.
            return {"ok": False, "demo_empty": True, "live_ask": str(live.get("askPx") or ""),
                    "live_bid": str(live.get("bidPx") or ""), "demo_ask": "", "demo_bid": "",
                    "buy_gap_pct": None, "sell_gap_pct": None}
        if not demo:
            return None
        try:
            live_ask, live_bid = Decimal(str(live["askPx"])), Decimal(str(live["bidPx"]))
            demo_ask, demo_bid = Decimal(str(demo["askPx"])), Decimal(str(demo["bidPx"]))
        except (InvalidOperation, KeyError, TypeError, ValueError):
            return None
        if min(live_ask, live_bid, demo_ask, demo_bid) <= 0:
            return None
        buy_gap = (demo_ask / live_ask - 1) * HUNDRED
        sell_gap = (demo_bid / live_bid - 1) * HUNDRED
        limit = Decimal(self.config.max_slippage_pct)
        return {"live_ask": format(live_ask, "f"), "live_bid": format(live_bid, "f"),
                "demo_ask": format(demo_ask, "f"), "demo_bid": format(demo_bid, "f"),
                "buy_gap_pct": format(buy_gap.quantize(Decimal("0.01")), "f"),
                "sell_gap_pct": format(sell_gap.quantize(Decimal("0.01")), "f"),
                "ok": buy_gap <= limit and sell_gap >= -limit}

    @staticmethod
    def _strategy_summary(key: str, ev: dict) -> str:
        """Short human text of one strategy's state for the scanner overview."""
        def arrow(value, up, down):
            return "—" if value is None else (up if value else down)
        if key == "APEX_RSI":
            rsi = ev.get("rsi")
            text = f"RSI {rsi:.1f}" if isinstance(rsi, (int, float)) else "RSI —"
            if ev.get("hma_rising") is not None:
                text += " · HMA " + arrow(ev.get("hma_rising"), "▲", "▼")
            return text
        if key == "VOLUME_FIB":
            return ("objem " + arrow(ev.get("volume_bullish"), "silný", "slabý") + " · "
                    + arrow(ev.get("above_ema"), "nad EMA", "pod EMA"))
        if key == "PSAR":
            return "SAR " + arrow(ev.get("sar_bull"), "modrý", "červený")
        if key == "HMA":
            return "HMA " + arrow(ev.get("hma_rising"), "zelená", "červená")
        if key == "T3":
            return "T3 " + arrow(ev.get("t3_bull"), "modrá", "červená")
        if key == "SWING_FIB":
            if ev.get("sf_pending"):
                return "čaká limit na dne"
            return "padá – čaká na dno" if ev.get("sf_falling") else "čaká na pád"
        if key == "TREND_PULLBACK":
            return ("trend " + arrow(ev.get("tp_pair_up"), "rastie", "padá") + " · BTC "
                    + arrow(ev.get("tp_btc_up"), "rastie", "padá"))
        return ""

    def _scan_row(self, instrument: str, positions: dict) -> dict[str, Any]:
        row: dict[str, Any] = {"instrument": instrument, "traded": instrument in self.config.instruments}
        overview: dict[str, dict] = {}
        for key, item in self.strategies.items():
            if key == str(self.config.strategy):
                continue
            try:
                other = item.evaluate(instrument, self.config.timeframe)
                overview[key] = {"signal": str(other.get("signal") or ""),
                                 "summary": self._strategy_summary(key, other),
                                 "reason": str(other.get("block_reason") or other.get("buy_zone") or "")}
            except Exception as exc:
                overview[key] = {"signal": "ERROR", "summary": "", "reason": f"{type(exc).__name__}"[:80]}
        try:
            ev = self.strategy.evaluate(instrument, self.config.timeframe)
            row.update({
                "signal": str(ev.get("signal") or ""), "rsi": ev.get("rsi"),
                "rsi_previous": ev.get("rsi_previous"), "price": ev.get("price"),
                "buy_zone": ev.get("buy_zone") or "", "block_reason": ev.get("block_reason") or "",
                "candle_ts": ev.get("signal_candle_ts") or "",
                "entries_filled": ev.get("entries_filled") or 0,
                "note": ev.get("signal_note") or "",
                "volume_bullish": ev.get("volume_bullish"), "volume_crossover": ev.get("volume_crossover"),
                "above_ema": ev.get("above_ema"), "fib_target": ev.get("fib_target"),
                "oscillator": ev.get("oscillator"), "signal_line": ev.get("signal_line"),
                "hma_rising": ev.get("hma_rising"), "hma_value": ev.get("hma_value"),
                "hma_turned": ev.get("hma_turned"), "sar_bull": ev.get("sar_bull"),
                "sar_value": ev.get("sar_value"), "sar_turned": ev.get("sar_turned"),
                "t3_bull": ev.get("t3_bull"),
                "sf_pending": ev.get("sf_pending"), "sf_falling": ev.get("sf_falling"),
                "sf_limit": ev.get("sf_limit"), "sf_tp": ev.get("sf_tp"),
            })
        except Exception as exc:
            row.update({"signal": "ERROR", "error": f"{type(exc).__name__}: {exc}"[:200]})
        position = positions.get(instrument)
        if position is not None and position.quantity > 0:
            info = {"quantity": format(position.quantity, "f"),
                    "entry_price": format(position.average_entry_price, "f"),
                    "cost_usdc": format(position.remaining_cost_usdc, "f"),
                    "opened_at_ms": position.opened_at_ms}
            try:
                price = Decimal(str(row.get("price")))
                value = position.quantity * price
                info["value_usdc"] = format(value.quantize(Decimal("0.01")), "f")
                if position.remaining_cost_usdc > 0:
                    pnl = value - position.remaining_cost_usdc
                    info["pnl_usdc"] = format(pnl.quantize(Decimal("0.01")), "f")
                    info["pnl_pct"] = format((pnl / position.remaining_cost_usdc * HUNDRED)
                                             .quantize(Decimal("0.01")), "f")
            except (InvalidOperation, TypeError, ValueError):
                pass
            row["position"] = info
        # The active strategy first, then the others (read-only overview).
        row["strategies"] = {str(self.config.strategy): {
            "signal": row.get("signal", ""), "summary": self._strategy_summary(str(self.config.strategy), row),
            "reason": str(row.get("block_reason") or row.get("buy_zone") or ""), "active": True}, **overview}
        return row

    def has_order_in_flight(self) -> bool:
        """True while a bot order (BUY or SELL) waits to be reconciled."""
        return bool((self._states().get(PENDING_KEY) or {}).get("client_order_id"))

    def has_open_strategy_exposure(self, *, offline: bool = False) -> bool:
        """True while a BKS order is in flight or a sellable BKS position is open.

        ``offline`` never calls OKX (dashboard polling): without cached lot rules a
        position counts as open, which only errs towards locking.
        """
        if (self._states().get(PENDING_KEY) or {}).get("client_order_id"):
            return True
        try:
            positions = self.positions.list_open_positions()
        except ValueError:
            return True
        for position in positions:
            if offline:
                cached = self._rules_cache.get(position.instrument)
                try:
                    rules = cached[1]
                    lot, minimum = _decimal(rules.get("lotSz"), "lotSz"), _decimal(rules.get("minSz"), "minSz")
                    if _floor(Decimal(str(position.quantity)), lot) < minimum:
                        continue
                except Exception:
                    pass
                return True
            if not self.is_dust(position.instrument, position.quantity):
                return True
        return False

    # ---------------------------------------------------------------- market
    def rules(self, instrument: str) -> dict:
        cached = self._rules_cache.get(instrument)
        now = time.monotonic()
        if cached and now - cached[0] < 600:
            return cached[1]
        rules = self.okx.get_instrument_rules(instrument)
        self._rules_cache[instrument] = (now, rules)
        return rules

    def is_dust(self, instrument: str, quantity) -> bool:
        """Quantity that cannot be sold (below minSz after lot rounding)."""
        try:
            rules = self.rules(instrument)
            lot = _decimal(rules.get("lotSz"), "lotSz")
            minimum = _decimal(rules.get("minSz"), "minSz")
            return _floor(Decimal(str(quantity)), lot) < minimum
        except Exception:
            return False  # Unknown -> not dust -> keeps the coin active (blocks new BUY).

    def is_dust_cached(self, instrument: str, quantity) -> bool:
        """Like is_dust, but only from already-cached lot rules (never calls OKX)."""
        cached = self._rules_cache.get(str(instrument).upper())
        if not cached:
            return False
        try:
            rules = cached[1]
            return _floor(Decimal(str(quantity)), _decimal(rules.get("lotSz"), "lotSz")) \
                < _decimal(rules.get("minSz"), "minSz")
        except Exception:
            return False

    def _book(self, instrument: str, *, execution: bool = False) -> dict[str, Decimal]:
        """LIVE ticker for decisions; ``execution`` prices orders off the DEMO book they fill in."""
        if execution:
            try:
                return self._parse_ticker(instrument, self.okx.get_ticker(instrument, demo=True))
            except Exception:
                pass  # DEMO book unavailable: fall back to the LIVE ticker.
        return self._parse_ticker(instrument, self.okx.get_ticker(instrument))

    @staticmethod
    def _parse_ticker(instrument: str, payload: dict) -> dict[str, Decimal]:
        rows = payload.get("data") or []
        if len(rows) != 1 or str(rows[0].get("instId") or "").upper() != instrument:
            raise ValueError(f"Ticker {instrument} nie je jednoznačný.")
        row = rows[0]
        return {"last": _decimal(row.get("last"), "last"), "bid": _decimal(row.get("bidPx"), "bidPx"),
                "ask": _decimal(row.get("askPx"), "askPx")}

    def _latest_confirmed_candle(self, instrument: str) -> dict | None:
        payload = self._candle_reader(instrument, self.config.timeframe, 5)
        for row in payload.get("data") or []:  # OKX returns newest first.
            if len(row) > 8 and str(row[8]) == "1":
                return {"timestamp_ms": int(row[0]), "high": row[2], "low": row[3],
                        "close": row[4], "confirm": "1"}
        return None

    def _signal_is_fresh(self, candle_ts: str) -> bool:
        try:
            start_ms = int(candle_ts)
        except (TypeError, ValueError):
            return False
        duration_ms = TIMEFRAME_SECONDS[self.config.timeframe] * 1000
        # The signal candle closed at start+duration. Buy only shortly after the close
        # (a fifth of the candle, at least 2 minutes): a late BUY pays a price the
        # signal never saw, e.g. after a restart or when a pair is switched on mid-candle.
        window_ms = min(duration_ms, max(120_000, duration_ms // 5))
        return int(self.clock() * 1000) < start_ms + duration_ms + window_ms

    def _entry_price(self, instrument: str, rules: dict) -> Decimal:
        """IOC BUY limit off the DEMO book, refused when the DEMO book is above LIVE.

        Signals come from the LIVE market; the order fills in the DEMO book, whose
        prices can drift away from LIVE on thin pairs. Buying there would record an
        entry the real chart never traded at, so such a BUY is skipped.
        """
        slip = Decimal(self.config.max_slippage_pct)
        live_ask = self._book(instrument)["ask"]
        # The order fills ONLY in the DEMO book: when DEMO answers with an EMPTY book
        # (no offers, e.g. EURC/ENA/XMSTR on 19. 12.) the order can never fill.
        # (A failed DEMO request still falls back to LIVE: the order itself then
        # goes to DEMO, which answers or refuses on its own.)
        try:
            demo_payload = self.okx.get_ticker(instrument, demo=True)
        except Exception:
            demo_ask = live_ask
        else:
            rows = demo_payload.get("data") or []
            if len(rows) == 1 and str(rows[0].get("instId") or "").upper() == instrument \
                    and not self._has_offers(rows[0]):
                raise ValueError(EMPTY_DEMO_BOOK)
            demo_ask = self._parse_ticker(instrument, demo_payload)["ask"]
        if live_ask > 0 and demo_ask > live_ask * (HUNDRED + slip) / HUNDRED:
            gap = (demo_ask / live_ask - 1) * HUNDRED
            raise ValueError(f"DEMO cena {format(demo_ask, 'f')} je o {gap:.2f} % vyššia ako LIVE "
                             f"{format(live_ask, 'f')} (povolený sklz {format(slip, 'f')} %). Nákup preskočený.")
        # The IOC limit never exceeds the LIVE ask + slippage: the order takes only
        # the DEMO offers priced like the real market, the rest is cancelled.
        base = min(demo_ask, live_ask) if live_ask > 0 else demo_ask
        return _floor(base * (HUNDRED + slip) / HUNDRED, _decimal(rules.get("tickSz"), "tickSz"))

    def _limit_entry_price(self, instrument: str, rules: dict, price: Decimal, limit_price) -> Decimal | None:
        """A strategy buy limit (Swing Fib): never pay more than the limit.

        None while the LIVE ask is still above the limit (no order, no attempt used).
        """
        limit = _floor(_decimal(limit_price, "limit"), _decimal(rules.get("tickSz"), "tickSz"))
        if limit <= 0 or self._book(instrument)["ask"] > limit:
            return None
        return min(price, limit)

    # ----------------------------------------------------------------- orders
    def _submit(self, *, instrument: str, side: str, size: Decimal, price: Decimal,
                purpose: str, candle_ts: str, reason: str, entry_price: Decimal | None = None) -> dict:
        try:
            result = self.orders.submit_limit_ioc(
                instrument=instrument, side=side, size=format(size, "f"), price=format(price, "f"),
                client_id_prefix="BKS",
            )
            client_id = result["clOrdId"]
        except OrderOutcomeUnknown as exc:
            client_id = exc.client_order_id
            result = {"clOrdId": client_id, "outcome": "UNKNOWN"}
        self._save(PENDING_KEY, {
            "client_order_id": client_id, "instrument": instrument, "side": side,
            "purpose": purpose, "candle_ts": candle_ts, "reason": reason,
            "created_at_ms": int(self.clock() * 1000),
            "entry_price": format(entry_price, "f") if entry_price is not None else "",
        })
        return {"action": f"{side.upper()}_SUBMITTED", "instrument": instrument, "purpose": purpose,
                "reason": reason, "clOrdId": client_id}

    def _filled_quantity(self, instrument: str, order_id: str) -> Decimal:
        if not order_id:
            return ZERO
        return sum((Decimal(str(row.get("quantity") or "0"))
                    for row in self.store.get_fills_for_order(instrument, order_id)), ZERO)

    def _settle_pending(self) -> str:
        """Return 'clear' when no order is in flight, otherwise 'waiting'."""
        states = self._states()
        pending = states.get(PENDING_KEY) or {}
        client_id = str(pending.get("client_order_id") or "")
        if not client_id:
            return "clear"
        instrument = str(pending["instrument"])
        intent = self.store.get_order_intent(client_id)
        if intent is None:
            # The intent is written before POST; no intent means no POST happened.
            self._save(PENDING_KEY, {})
            return "clear"
        if intent["status"] in {"PENDING", "UNKNOWN"}:
            self.orders.reconcile_by_client_id(instrument=instrument, client_order_id=client_id)
            intent = self.store.get_order_intent(client_id) or intent
            if intent["status"] in {"PENDING", "UNKNOWN"}:
                return "waiting"
        filled = self._filled_quantity(instrument, str(intent.get("order_id") or "")) \
            if intent["status"] == "RESOLVED" else ZERO
        side = str(pending.get("side"))
        candle_ts = str(pending.get("candle_ts") or "")
        summary = self._fill_summary(instrument, str(intent.get("order_id") or "")) if filled > 0 else None
        flat = True
        if filled > 0 and side == "buy":
            self.strategy.mark_buy(instrument, candle_ts)
        elif side == "sell":
            position = self.positions.get_open_position(instrument)
            flat = position is None or self.is_dust(instrument, position.quantity)
            base_key = instrument.split("-")[0].upper()
            exit_state = states.get(base_key, {})
            # A sale filled in several pieces is announced once, with the total,
            # when the position is closed (not once per partial fill).
            acc = exit_state.get("sell_acc") or {}
            if summary is not None:
                qty = Decimal(str(acc.get("qty") or "0")) + summary["qty"]
                value = Decimal(str(acc.get("value") or "0")) + summary["value"]
                acc = {"qty": format(qty, "f"), "value": format(value, "f"), "n": int(acc.get("n") or 0) + 1}
            if flat:
                if filled > 0 or position is None:
                    self.strategy.mark_sell(instrument, candle_ts)
                exit_state.pop("exit", None)
                exit_state.pop("sell_acc", None)
                if acc.get("qty") and Decimal(acc["qty"]) > 0:
                    qty, value = Decimal(acc["qty"]), Decimal(acc["value"])
                    summary = {"qty": qty, "value": value, "avg": value / qty, "pieces": int(acc.get("n") or 1)}
            elif summary is not None:
                exit_state["sell_acc"] = acc
            self._save(base_key, exit_state)
            if not flat and summary is not None:
                self._save(PENDING_KEY, {})
                return "clear"  # partial piece: stay quiet, the total follows
        self._save(PENDING_KEY, {})
        if intent["status"] == "RESOLVED":
            if summary is None:
                # Visible in the server log and on the dashboard, not only on Telegram.
                print(f"[AUTOTRADER] {side.upper()}_NOT_FILLED | instrument={instrument} | "
                      f"clOrdId={client_id} | DEMO burza nemala ponuku za povolenú cenu", flush=True)
                self._save("LAST_UNFILLED", {"instrument": instrument, "side": side, "client_order_id": client_id,
                                             "at_ms": int(self.clock() * 1000)})
            self._notify(self._trade_message(pending, summary, still_open=False))
        return "clear"

    def _trade_message(self, pending: dict, summary: dict | None, *, still_open: bool = False) -> str:
        from botko_engine.notify.telegram import fmt_num
        instrument = str(pending.get("instrument"))
        side = str(pending.get("side"))
        reason = str(pending.get("reason") or "")
        label = REASON_LABELS.get(reason, reason)
        strategy = STRATEGY_LABELS.get(str(self.config.strategy), str(self.config.strategy))
        if summary is None:
            if side == "buy":
                return (f"⚪ Nákup {instrument} sa nevykonal\nDEMO burza nemala ponuku za bežnú cenu "
                        f"(signál {label}). Nič sa nekúpilo.")
            return f"⚠️ Predaj {instrument} sa nevykonal ({label}). Bot to skúsi znova o 20 s."
        qty, avg, value = summary["qty"], summary["avg"], summary["value"]
        line = f"{fmt_num(qty)} za {fmt_num(avg)} = {value.quantize(Decimal('0.01'))} USDC"
        if side == "buy":
            return f"🟢 NÁKUP · {instrument} (DEMO)\n{line}\nDôvod: {label}\nStratégia: {strategy}"
        text = f"🔴 PREDAJ · {instrument} (DEMO)\n{line}\nDôvod: {label}"
        try:
            entry = Decimal(str(pending.get("entry_price") or ""))
            if entry > 0:
                pct = (avg / entry - 1) * HUNDRED
                pnl = (avg - entry) * qty
                sign = "+" if pnl >= 0 else ""
                text += (f"\n{'✅ Zisk' if pnl >= 0 else '❌ Strata'}: {sign}{pnl.quantize(Decimal('0.01'))} USDC "
                         f"({sign}{pct.quantize(Decimal('0.01'))} %) pred poplatkom za predaj")
        except (InvalidOperation, ValueError):
            pass
        if int(summary.get("pieces") or 1) > 1:
            text += f"\nPredané po kúskoch ({summary['pieces']}×), spolu."
        if still_open:
            text += "\nPredala sa iba časť – zvyšok bot dopredá v ďalších kolách."
        return text

    # ------------------------------------------------------------------ exits
    def _exit_reason(self, position, evaluation: dict | None) -> tuple[str, str]:
        """Return (reason, candle_ts) when the position must be closed, else ("", "")."""
        instrument = position.instrument
        decide = getattr(self.strategy, "exit_decision", None)
        if callable(decide):
            # Strategies with their own exit rules (e.g. Volume + Fib).
            decision = decide(position, self.config.timeframe)
            if decision.get("reason"):
                return str(decision["reason"]), str(decision.get("candle_ts") or "")
            live_stop, take_profit = decision.get("live_stop"), decision.get("live_take_profit")
            live_exit = decision.get("live_exit_below")
            if live_stop is None and take_profit is None and live_exit is None:
                return "", ""
            bid = self._book(instrument)["bid"]
            if live_stop is not None and bid <= Decimal(str(live_stop)):
                return str(decision.get("live_stop_reason") or "LIVE_STOP"), str(decision.get("candle_ts") or "")
            if live_exit is not None and bid <= Decimal(str(live_exit)):
                # The indicator already turned red on the still-forming candle.
                return str(decision.get("live_exit_reason") or "LIVE_EXIT"), str(decision.get("candle_ts") or "")
            if take_profit is not None and bid >= Decimal(str(take_profit)):
                return "TAKE_PROFIT", str(decision.get("candle_ts") or "")
            return "", ""
        stop = position.average_entry_price * (HUNDRED - self.exits.settings.stop_loss_pct) / HUNDRED
        candle_ts = ""
        candle = self._latest_confirmed_candle(instrument)
        if candle is not None and candle["timestamp_ms"] >= int(position.opened_at_ms):
            candle_ts = str(candle["timestamp_ms"])
            try:
                decision = self.exits.evaluate(position, candle)
            except ValueError:
                # E.g. the weighted entry changed on this candle (mode B). Keep the
                # initial stop-loss and the live check below; retry next candle.
                decision = None
            if decision is not None and decision.action == "EXIT_SIGNAL":
                return decision.reason, candle_ts
            if decision is not None and decision.stop_price is not None:
                stop = decision.stop_price
        if evaluation and evaluation.get("sell"):
            return "RSI_SELL", str(evaluation.get("signal_candle_ts") or candle_ts)
        # Live hard stop between confirmed candles, using only the stop derived
        # from already-confirmed peaks (never from a still-forming candle high).
        if self._book(instrument)["bid"] <= stop:
            return "LIVE_STOP", candle_ts
        return "", ""

    def _submit_exit(self, position, reason: str, candle_ts: str, attempts: int) -> dict:
        instrument = position.instrument
        coin = instrument.split("-")[0].upper()
        state = self._states().get(coin, {})
        state["exit"] = {"reason": reason, "attempts": attempts + 1, "candle_ts": candle_ts,
                         "started_at_ms": (state.get("exit") or {}).get("started_at_ms") or int(self.clock() * 1000)}
        self._save(coin, state)  # Count the attempt before the POST.
        rules = self.rules(instrument)
        size = _floor(position.quantity, _decimal(rules.get("lotSz"), "lotSz"))
        price = self._book(instrument, execution=True)["bid"] * (HUNDRED - Decimal(self.config.max_slippage_pct)) / HUNDRED
        return self._submit(instrument=instrument, side="sell", size=size, price=price,
                            purpose="EXIT", candle_ts=candle_ts, reason=reason,
                            entry_price=position.average_entry_price)

    # ----------------------------------------------------------------- manual
    def _manual_guard(self) -> None:
        if not self.env_reader("BOTKO_ORDER_EXECUTION_ENABLED"):
            raise PermissionError("Zadávanie objednávok je na Renderi vypnuté (BOTKO_ORDER_EXECUTION_ENABLED).")
        if (self._states().get(PENDING_KEY) or {}).get("client_order_id") or self.store.get_unresolved_order_intent():
            raise ValueError("Práve sa vybavuje iná objednávka. Skús to znova o 20 sekúnd.")
        wait = self.orders.submission_pause_remaining()
        if wait > 0:
            raise ValueError(f"Bezpečnostná pauza medzi objednávkami – skús o {max(1, round(wait))} s.")

    def _locked(self):
        if not self._cycle_lock.acquire(timeout=30):
            raise RuntimeError("Bot práve vyhodnocuje trh; skús to o chvíľu.")

    def manual_buy(self, instrument: str, usdc) -> dict:
        """Owner's manual BUY. It becomes a bot (BKS) position: the active strategy
        protects it (stop-loss etc.) and the owner can sell it any time."""
        self._locked()
        try:
            self._manual_guard()
            instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
            try:
                amount = Decimal(str(usdc).strip().replace(",", "."))
            except InvalidOperation:
                raise ValueError("Suma musí byť číslo.") from None
            if not amount.is_finite() or not Decimal("1") <= amount <= Decimal("1000"):
                raise ValueError("Suma na ručný nákup musí byť 1 až 1000 USDC.")
            open_positions = [p for p in self.positions.list_open_positions()
                              if not self.is_dust(p.instrument, p.quantity)]
            if any(p.instrument == instrument for p in open_positions):
                raise ValueError("Na tomto páre už bot drží pozíciu. Najprv ju predaj.")
            if len(open_positions) >= self.effective_parallel():
                raise ValueError(f"Limit paralelných obchodov je naplnený ({len(open_positions)}/"
                                 f"{self.effective_parallel()}). Zvýš ho v nastaveniach alebo niečo predaj.")
            rules = self.rules(instrument)
            price = self._entry_price(instrument, rules)
            size = _floor(amount / price, _decimal(rules.get("lotSz"), "lotSz"))
            result = {"state": "order", **self._submit(instrument=instrument, side="buy", size=size, price=price,
                                                       purpose="ENTRY", candle_ts="", reason="MANUAL_BUY")}
            self._log_cycle(result)
            return result
        finally:
            self._cycle_lock.release()

    def manual_sell(self, instrument: str, owner: str = "AUTO") -> dict:
        """Owner's manual SELL of the whole position, any time.

        AUTO (BKS, bot) positions go through the bot's exit path: the strategy is
        told about the sale and a partial IOC fill is finished by the next cycles.
        MANUAL (BKO) positions are sold with their own BKO inventory.
        """
        self._locked()
        try:
            self._manual_guard()
            instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
            owner = str(owner or "AUTO").upper()
            if owner == "AUTO":
                position = self.positions.get_open_position(instrument)
                if position is None or self.is_dust(instrument, position.quantity):
                    raise ValueError("Bot na tomto páre nemá pozíciu na predaj.")
                coin = instrument.split("-")[0].upper()
                attempts = int(((self._states().get(coin) or {}).get("exit") or {}).get("attempts") or 0)
                try:
                    result = {"state": "order", **self._submit_exit(position, "MANUAL_SELL", "", attempts)}
                except OKXError as exc:
                    if getattr(exc, "code", None) is None:
                        raise
                    # OKX refused this attempt; the saved exit makes the next cycles retry it.
                    print(f"[AUTOTRADER] manual sell {instrument} refused by OKX: {exc}", flush=True)
                    raise ValueError(f"OKX tento pokus odmietlo ({exc}). Bot predaj zopakuje o 20 s "
                                     "(pri zapnutom automatickom obchodovaní).") from exc
                self._log_cycle(result)
                return result
            if owner != "MANUAL":
                raise ValueError("Typ pozície musí byť AUTO alebo MANUAL.")
            position = type(self.positions)(self.store, prefixes=("BKO",)).get_open_position(instrument)
            if position is None or self.is_dust(instrument, position.quantity):
                raise ValueError("Na tomto páre nie je ručná pozícia na predaj.")
            rules = self.rules(instrument)
            size = _floor(position.quantity, _decimal(rules.get("lotSz"), "lotSz"))
            price = _floor(self._book(instrument, execution=True)["bid"]
                           * (HUNDRED - Decimal(self.config.max_slippage_pct)) / HUNDRED,
                           _decimal(rules.get("tickSz"), "tickSz"))
            outcome = self.orders.submit_limit_ioc(instrument=instrument, side="sell", size=format(size, "f"),
                                                   price=format(price, "f"), client_id_prefix="BKO")
            result = {"state": "order", "action": "SELL_SUBMITTED", "instrument": instrument,
                      "purpose": "MANUAL", "reason": "MANUAL_SELL", "clOrdId": outcome.get("clOrdId")}
            self._log_cycle(result)
            return result
        finally:
            self._cycle_lock.release()

    # ------------------------------------------------------------------ cycle
    def compound_status(self, *, max_age_s: float = 30.0, fresh: bool = False) -> dict[str, Any]:
        """Compound interest state (cached; never raises). See trading/compound.py."""
        from botko_engine.trading import compound
        now = self.clock()
        cached = getattr(self, "_compound_cache", None)
        if cached and not fresh and now - cached[0] < max_age_s:
            return cached[1]
        try:
            result = compound.status(compound.load(self.store), self.store.list_botko_fills(),
                                     self.store.get_engine_settings())
        except Exception as exc:   # unknown P&L: fall back to the fixed amount, never crash the cycle
            result = {"configured": False, "enabled": False, "error": f"{type(exc).__name__}"}
        self._compound_cache = (now, result)
        return result

    def effective_parallel(self) -> int:
        c = self.compound_status()
        return int(c["parallel"]) if c.get("enabled") else int(self.config.max_parallel_trades)

    def order_limit_usdc(self) -> Decimal | None:
        """The per-order limit the order service enforces (saved risk limit, else its default)."""
        try:
            saved = self.store.get_engine_settings().get("max_order_usdc")
            if saved:
                value = Decimal(str(saved))
                return value if value.is_finite() and value > 0 else None
        except Exception:
            pass
        value = getattr(self.orders, "max_quote_per_order", None)
        try:
            value = Decimal(str(value))
            return value if value.is_finite() and value > 0 else None
        except Exception:
            return None

    def effective_order_usdc(self) -> Decimal:
        """Amount of one automatic BUY. Never above the per-order limit: a bigger
        order would be refused by the order service and the signal lost."""
        c = self.compound_status()
        amount = Decimal(str(c["order_usdc"])) if c.get("enabled") else Decimal(self.config.order_usdc)
        limit = self.order_limit_usdc()
        return min(amount, limit) if limit is not None else amount

    def daily_loss_status(self, *, max_age_s: float = 30.0) -> dict[str, Any]:
        """Today's realized P&L against the daily loss limit (cached; never raises).

        When the loss reaches capital x max_daily_loss_pct, new automatic BUYs stop
        until local midnight. Exits, stops and manual trades are never blocked.
        """
        from botko_engine.trading.daily import daily_loss_limit, day_stats
        now = self.clock()
        cached = getattr(self, "_daily_cache", None)
        if cached and now - cached[0] < max_age_s:
            return cached[1]
        try:
            limit = daily_loss_limit(self.store.get_engine_settings())
            stats = day_stats(self.store.list_botko_fills(), now)
            realized = stats["realized_usdc"]
            blocked = limit > 0 and realized <= -limit
            result = {"day": stats["day"], "limit_usdc": format(limit, "f"),
                      "realized_usdc": format(realized.quantize(Decimal("0.01")), "f"),
                      "closed_trades": stats["closed_trades"], "blocked": blocked}
        except Exception as exc:   # unknown P&L must not invent a block or crash the cycle
            result = {"blocked": False, "error": f"{type(exc).__name__}"}
        if result.get("blocked"):
            # Kept in engine settings: enable() rewrites the engine state and must not re-arm it.
            if self.store.get_engine_settings().get("daily_loss_notified_day") != result["day"]:
                self.store.save_engine_settings({"daily_loss_notified_day": result["day"]}, int(now * 1000))
                self._notify(f"⛔ Denný limit straty dosiahnutý (DEMO)\nDnes {result['realized_usdc']} USDC, "
                             f"limit −{result['limit_usdc']} USDC.\nBot do polnoci nekupuje. Otvorené pozície "
                             "ďalej stráži a predá podľa stratégie.")
        self._daily_cache = (now, result)
        return result

    def _candle_reader(self, instrument: str, bar: str, limit: int) -> dict:
        from botko_engine.strategy.candles45 import read_candles
        return read_candles(lambda i, b, n: self.okx.get_candles(i, okx_bar(b), n), instrument, bar, limit)

    def market_filter_status(self) -> dict[str, Any]:
        """Filter settings plus the last known BTC state (refreshed at most once a minute)."""
        s = self.market_filter.settings
        out: dict[str, Any] = {"enabled": bool(s.enabled), "timeframe": s.timeframe, "ema_len": int(s.ema_len),
                               "label": s.label()}
        if s.enabled:
            try:
                state = self.market_filter.check(self._candle_reader)
                out.update({"ok": state["ok"], "up": state.get("up"), "close": state.get("close"),
                            "ema": state.get("ema"), "reason": state.get("reason") or ""})
            except Exception as exc:
                out.update({"ok": False, "up": None, "reason": f"{type(exc).__name__}"[:80]})
        return out

    def status(self) -> dict[str, Any]:
        states = self._states()
        engine = states.get(ENGINE_KEY, {})
        return {
            "daily_loss": self.daily_loss_status(),
            "paused": self.paused(),
            "market_filter": self.market_filter_status(),
            "chop_filter": {"enabled": bool(self.chop_filter.enabled), "length": int(self.chop_filter.length),
                            "min_adx": float(self.chop_filter.min_adx), "label": self.chop_filter.label()},
            "compound": self.compound_status(),
            "mode": "DEMO",
            "env_order_execution_enabled": self.env_reader("BOTKO_ORDER_EXECUTION_ENABLED"),
            "env_auto_trading_enabled": self.env_reader("BOTKO_AUTO_TRADING_ENABLED"),
            "switch_on": self.switch_on(),
            "active": self.env_allows() and self.switch_on(),
            "entry_mode": str(self.apex.settings.entry_mode).upper() if self.config.strategy == "APEX_RSI" else "A",
            "strategy": str(self.config.strategy),
            "strategy_label": STRATEGY_LABELS.get(str(self.config.strategy), ""),
            "config": self.config.as_dict(),
            "halted_reason": engine.get("halted_reason") or "",
            "disabled_reason": engine.get("disabled_reason") or "",
            "consecutive_errors": int(engine.get("consecutive_errors") or 0),
            "pending_order": states.get(PENDING_KEY) or None,
            "last_unfilled": states.get("LAST_UNFILLED") or None,
            "exits_in_progress": {key: value["exit"] for key, value in states.items()
                                  if isinstance(value, dict) and value.get("exit")},
            "last_cycle": self.last_status,
        }

    def run_cycle(self) -> dict[str, Any]:
        if not self._cycle_lock.acquire(blocking=False):
            return {"state": "busy"}
        try:
            result = self._run_cycle()
            if result.get("state") not in {"disabled", "halted"}:
                engine = self._states().get(ENGINE_KEY, {})
                if engine.get("consecutive_errors"):
                    engine["consecutive_errors"] = 0
                    self._save(ENGINE_KEY, engine)
        except Exception as exc:
            engine = self._states().get(ENGINE_KEY, {})
            errors = int(engine.get("consecutive_errors") or 0) + 1
            engine.update({"consecutive_errors": errors, "last_error": f"{type(exc).__name__}: {exc}"[:500]})
            self._save(ENGINE_KEY, engine)
            result = {"state": "error", "error": f"{type(exc).__name__}: {exc}"[:500]}
            if errors >= int(self.config.max_consecutive_errors):
                self.halt(f"{errors} chýb za sebou; posledná: {result['error']}")
                result["state"] = "halted"
        finally:
            self._cycle_lock.release()
        result["at_ms"] = int(self.clock() * 1000)
        self.last_status = result
        self._log_cycle(result)
        return result

    def _log_cycle(self, result: dict[str, Any]) -> None:
        """One stdout line per change (state, new candle, signal, error, order); never secrets."""
        parts = [f"state={result.get('state')}"]
        for instrument, item in sorted((result.get("signals") or {}).items()):
            parts.append(f"{instrument}:{item.get('signal') or '-'} rsi={item.get('rsi')} "
                         f"candle={item.get('candle_ts')} {item.get('block_reason') or ''}".rstrip())
        for instrument, error in sorted((result.get("errors") or {}).items()):
            parts.append(f"{instrument}:ERROR {error}")
        for key in ("action", "instrument", "purpose", "reason", "clOrdId", "error"):
            if result.get(key):
                parts.append(f"{key}={result[key]}")
        line = " | ".join(parts)
        if line != getattr(self, "_last_log_line", None):
            self._last_log_line = line
            print(f"[AUTOTRADER] {line}", flush=True)

    def _run_cycle(self) -> dict[str, Any]:
        if (self._states().get(PENDING_KEY) or {}).get("client_order_id"):
            # Always finish bookkeeping of an order already sent, even after the
            # kill switch: its fill must reach strategy state. Never sends orders.
            if self._settle_pending() == "waiting":
                return {"state": "waiting_for_order"}
        if not (self.env_allows() and self.switch_on()):
            return {"state": "disabled"}
        self.config.validate()
        if self.store.get_unresolved_order_intent():
            return {"state": "waiting_for_other_order"}
        if self.orders.submission_pause_remaining() > 0:
            return {"state": "pausing"}

        allowed = self.okx.get_account_allowed_usdc_spot_pairs()
        universe = [inst for inst in self.config.instruments if inst in allowed]
        try:
            positions = [p for p in self.positions.list_open_positions()
                         if not self.is_dust(p.instrument, p.quantity)]
        except ValueError as exc:
            self.halt(f"Nekonzistentný ledger strategických pozícií: {exc}")
            return {"state": "halted", "error": str(exc)}
        self.strategy.refresh_active_positions()
        states = self._states()
        evaluations: dict[str, dict] = {}
        errors: dict[str, str] = {}

        # 1) Exits have priority over any new entry.
        for position in positions:
            instrument = position.instrument
            coin = instrument.split("-")[0].upper()
            if instrument not in allowed:
                errors[instrument] = "Pár nie je povolený pre účet; exit sa nedá odoslať."
                continue
            exit_state = (states.get(coin) or {}).get("exit") or {}
            attempts = int(exit_state.get("attempts") or 0)
            try:
                if exit_state:
                    reason, candle_ts = str(exit_state.get("reason")), str(exit_state.get("candle_ts") or "")
                else:
                    evaluations[instrument] = self.strategy.evaluate(instrument, self.config.timeframe)
                    reason, candle_ts = self._exit_reason(position, evaluations[instrument])
            except Exception as exc:
                errors[instrument] = f"{type(exc).__name__}: {exc}"[:300]
                continue
            if not reason:
                continue
            if attempts >= int(self.config.max_exit_attempts):
                self.halt(f"Exit {instrument} ({reason}) sa nepodaril ani po {attempts} pokusoch.")
                return {"state": "halted", "instrument": instrument}
            try:
                return {"state": "order", **self._submit_exit(position, reason, candle_ts, attempts)}
            except ValueError as exc:
                # e.g. insufficient base balance: the ledger and the account disagree.
                self.halt(f"Exit {instrument} nebolo možné odoslať: {exc}")
                return {"state": "halted", "instrument": instrument, "error": str(exc)}

        # 2) Entries.
        signals: dict[str, dict] = {}
        for instrument in universe:
            coin = instrument.split("-")[0].upper()
            try:
                evaluation = evaluations.get(instrument) or self.strategy.evaluate(instrument, self.config.timeframe)
            except Exception as exc:
                errors[instrument] = f"{type(exc).__name__}: {exc}"[:300]
                continue
            signals[instrument] = {
                "signal": str(evaluation.get("signal") or ""),
                "rsi": evaluation.get("rsi"), "rsi_previous": evaluation.get("rsi_previous"),
                "price": evaluation.get("price"), "buy_zone": evaluation.get("buy_zone") or "",
                "block_reason": evaluation.get("block_reason") or "",
                "candle_ts": evaluation.get("signal_candle_ts") or "",
            }
            if not evaluation.get("buy"):
                continue
            open_coins = {p.instrument for p in positions}
            if self.paused():
                signals[instrument].update({
                    "signal": "BLOCKED",
                    "block_reason": "Pauza – nové nákupy sú pozastavené (pozície bot stráži)",
                })
                continue
            if self.market_filter.settings.enabled:
                market = self.market_filter.check(self._candle_reader)
                if not market["ok"]:
                    signals[instrument].update({"signal": "BLOCKED", "block_reason": market["reason"]})
                    continue
            if self.chop_filter.enabled:
                from botko_engine.strategy import chop_filter
                chop = chop_filter.check(self.chop_filter, self._candle_reader, instrument, self.config.timeframe)
                if not chop["ok"]:
                    signals[instrument].update({"signal": "BLOCKED", "block_reason": chop["reason"]})
                    continue
            daily = self.daily_loss_status()
            if daily.get("blocked"):
                signals[instrument].update({
                    "signal": "BLOCKED",
                    "block_reason": f"Denný limit straty dosiahnutý ({daily['realized_usdc']} USDC) – nové nákupy až zajtra",
                })
                continue
            parallel = self.effective_parallel()
            if instrument not in open_coins and len(open_coins) >= parallel:
                signals[instrument].update({
                    "signal": "BLOCKED",
                    "block_reason": f"Limit paralelných obchodov ({len(open_coins)}/{parallel})",
                })
                continue
            compound_state = self.compound_status()
            if compound_state.get("enabled") and compound_state.get("blocked_reason"):
                signals[instrument].update({"signal": "BLOCKED", "block_reason": compound_state["blocked_reason"]})
                continue
            candle_ts = str(evaluation.get("signal_candle_ts") or "")
            coin_state = states.get(coin) or {}
            if not candle_ts or coin_state.get("last_buy_attempt_candle") == candle_ts:
                continue
            limit_price = evaluation.get("limit_price")
            if limit_price is None and not self._signal_is_fresh(candle_ts):
                errors[instrument] = "BUY signál prišiel neskoro po zatvorení sviečky; preskočený."
                signals[instrument].update({"signal": "BLOCKED",
                                            "block_reason": "Signál je starý – nákup by bol za inú cenu"})
                continue
            try:
                rules = self.rules(instrument)
                # Checked before the attempt is recorded: the next cycle retries while
                # the signal is still fresh and the DEMO book may have come back to LIVE.
                price = self._entry_price(instrument, rules)
                if limit_price is not None:
                    price = self._limit_entry_price(instrument, rules, price, limit_price)
                    if price is None:
                        # The live price is above the strategy's buy limit: keep waiting.
                        signals[instrument].update({"signal": "WAIT",
                                                    "block_reason": "Cena je ešte nad nákupným limitom"})
                        continue
            except ValueError as exc:
                errors[instrument] = f"BUY zamietnutý pred odoslaním: {exc}"[:300]
                signals[instrument].update({"signal": "BLOCKED", "block_reason": str(exc)[:200]})
                continue
            except Exception as exc:
                errors[instrument] = f"{type(exc).__name__}: {exc}"[:300]
                continue
            coin_state["last_buy_attempt_candle"] = candle_ts
            self._save(coin, coin_state)  # Persist before POST: never two BUYs per candle.
            try:
                size = _floor(self.effective_order_usdc() / price, _decimal(rules.get("lotSz"), "lotSz"))
                return {"state": "order", "buy_zone": evaluation.get("buy_zone"), **self._submit(
                    instrument=instrument, side="buy", size=size, price=price, purpose="ENTRY",
                    candle_ts=candle_ts, reason=str(evaluation.get("buy_zone") or "BUY"),
                )}
            except ValueError as exc:
                # Risk limit, balance or minimum size: skip this signal, keep running.
                errors[instrument] = f"BUY zamietnutý pred odoslaním: {exc}"[:300]
            except Exception as exc:
                errors[instrument] = f"{type(exc).__name__}: {exc}"[:300]
        return {"state": "idle", "open_positions": [p.instrument for p in positions],
                "signals": signals, "errors": errors}
