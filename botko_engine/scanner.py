"""Account-eligible OKX EEA SPOT/USDC liquidity scanner.

Ranks only pairs explicitly enabled for the connected account. This module is
read-only: it does not evaluate strategies or submit orders.
"""
from decimal import Decimal, InvalidOperation
import time


DEFAULT_EXCLUDED_SYMBOLS = frozenset({
    "BTC-USDC", "ETH-USDC", "USDT-USDC", "DAI-USDC", "FDUSD-USDC",
    "ZEC-USDC", "ENA-USDC", "LIT-USDC", "CT-USDC", "XMSTR-USDC",
    "XSOXL-USDC", "XANT-USDC", "HYPE-USDC", "TAO-USDC", "XRP-USDC",
    "XNVDA-USDC", "RENDER-USDC", "XVID-USDC", "PEPE-USDC", "XSKHY-USDC",
})
DEFAULT_INITIAL_SYMBOLS = (
    "SOL-USDC", "SUI-USDC", "DOGE-USDC", "ADA-USDC", "AVAX-USDC",
    "LINK-USDC", "TON-USDC", "NEAR-USDC", "APT-USDC", "TRX-USDC",
    "LTC-USDC", "AAVE-USDC", "UNI-USDC", "POL-USDC", "TIA-USDC", "PUMP-USDC",
)


def _positive(value, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid ticker {field}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Invalid ticker {field}")
    return number


class TopLiquidityScanner:
    """Rank the top N account-enabled SPOT/USDC instruments by 24h quote volume."""

    def __init__(
        self,
        okx_client,
        *,
        limit: int = 20,
        min_quote_volume_usdc: Decimal = Decimal("500000"),
        max_ticker_age_ms: int = 60_000,
        max_spread_pct: Decimal = Decimal("1.0"),
        excluded_symbols=None,
        initial_symbols=None,
        now_ms=None,
    ):
        if isinstance(limit, bool) or not 1 <= int(limit) <= 100:
            raise ValueError("Scanner limit must be between 1 and 100")
        minimum = Decimal(str(min_quote_volume_usdc))
        if not minimum.is_finite() or minimum < 0:
            raise ValueError("Minimum quote volume must be finite and non-negative")
        if isinstance(max_ticker_age_ms, bool) or int(max_ticker_age_ms) <= 0:
            raise ValueError("Ticker age limit must be positive")
        spread_limit = Decimal(str(max_spread_pct))
        if not spread_limit.is_finite() or spread_limit <= 0 or spread_limit > 100:
            raise ValueError("Maximum spread must be finite and between 0 and 100 percent")
        self.max_spread_pct = spread_limit
        self.okx = okx_client
        self.limit = int(limit)
        self.minimum = minimum
        self.max_ticker_age_ms = int(max_ticker_age_ms)
        self.excluded_symbols = frozenset(
            str(item).strip().upper() for item in
            (DEFAULT_EXCLUDED_SYMBOLS if excluded_symbols is None else excluded_symbols)
        )
        self.initial_symbols = tuple(
            str(item).strip().upper() for item in
            (DEFAULT_INITIAL_SYMBOLS if initial_symbols is None else initial_symbols)
        )
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))

    def scan(self) -> list[dict]:
        """Return ranked rows; malformed/stale individual tickers are excluded."""
        allowed = self.okx.get_account_allowed_usdc_spot_pairs()
        if not allowed:
            return []
        payload = self.okx.get_spot_tickers()
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ValueError("OKX SPOT ticker snapshot failed")
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise ValueError("OKX SPOT ticker response has invalid data")
        now = self.now_ms()
        if isinstance(now, bool) or not isinstance(now, int) or now <= 0:
            raise ValueError("Invalid local scanner clock")

        ranked = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            instrument = str(row.get("instId") or "").upper()
            if (instrument not in allowed or not instrument.endswith("-USDC")
                    or instrument.count("-") != 1 or instrument in seen
                    or instrument in self.excluded_symbols):
                continue
            try:
                volume = _positive(row.get("volCcy24h"), "24h quote volume")
                last = _positive(row.get("last"), "last price")
                bid = _positive(row.get("bidPx"), "best bid")
                ask = _positive(row.get("askPx"), "best ask")
                timestamp = int(str(row.get("ts")))
                if timestamp <= 0 or str(timestamp) != str(row.get("ts")):
                    continue
                age = now - timestamp
                if age < -5_000 or age > self.max_ticker_age_ms:
                    continue
                if ask < bid:
                    continue
                midpoint = (ask + bid) / Decimal("2")
                spread_pct = (ask - bid) / midpoint * Decimal("100")
                if spread_pct > self.max_spread_pct:
                    continue
            except (ValueError, TypeError, InvalidOperation):
                continue
            seen.add(instrument)
            ranked.append({
                "instrument": instrument,
                "quote_volume_24h_usdc": volume,
                "last_price": last,
                "bid_price": bid,
                "ask_price": ask,
                "spread_pct": spread_pct,
                "ticker_timestamp_ms": timestamp,
            })
        ranked.sort(key=lambda item: (-item["quote_volume_24h_usdc"], item["instrument"]))
        qualified = [
            item for item in ranked
            if item["quote_volume_24h_usdc"] >= self.minimum
        ]
        if len(qualified) >= 5:
            return qualified[:self.limit]

        # APEX's fallback universe is retained only when the current account
        # allowlist and fresh ticker/spread checks also approve the pair.
        by_instrument = {item["instrument"]: item for item in ranked}
        fallback = [
            by_instrument[instrument] for instrument in self.initial_symbols
            if instrument in by_instrument
        ][:self.limit]
        return fallback if fallback else qualified[:self.limit]
