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

PROFILE_KEY = "strategy_profile_v1"
HISTORY_KEY = "strategy_profile_history_v1"
HISTORY_LIMIT = 20
TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1H", "2H", "4H")
# Changing these while a strategy position or order is open would mix the
# state of two different strategies; they are locked until the bot is flat.
LOCKED_WHILE_OPEN = ("timeframe", "entry_mode")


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
            **{f.name: getattr(apex, f.name) for f in fields(cls) if hasattr(apex, f.name)
               and f.name not in {"entry_mode"}},
            **{f.name: getattr(exits, f.name) for f in fields(cls) if hasattr(exits, f.name)},
        }
        try:
            return cls.from_dict(raw)
        except ValueError:
            # A broken env value must not block the dashboard; keep APEX defaults.
            return cls.from_dict({**raw, "instruments": [], "order_usdc": "50",
                                  "max_slippage_pct": "0.5", "entry_mode": "A", "timeframe": "15m",
                                  "max_parallel_trades": 3})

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
        profile = cls(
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
                       max_parallel_trades=int(self.max_parallel_trades))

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
