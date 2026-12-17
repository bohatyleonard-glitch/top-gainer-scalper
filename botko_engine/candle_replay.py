"""Safe replay selection for confirmed OKX candles after a strategy fill."""
from decimal import Decimal, InvalidOperation


def _positive(value, field):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid OKX candle {field}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Invalid OKX candle {field}")
    return number


def confirmed_candles_after_entry(
    payload: dict,
    *,
    entry_timestamp_ms: int,
    last_processed_timestamp_ms: int | None = None,
    interval_ms: int = 900_000,
) -> list[dict]:
    """Return gap-free, confirmed candles wholly after the strategy entry.

    OKX candle timestamps identify candle *opens*. The candle containing the
    fill is deliberately skipped unless the fill occurred exactly at its open.
    Missing historical coverage or gaps fail closed instead of silently
    skipping possible stop-loss touches.
    """
    for value, name in ((entry_timestamp_ms, "entry timestamp"), (interval_ms, "interval")):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"Invalid {name}")
    if last_processed_timestamp_ms is not None:
        if (isinstance(last_processed_timestamp_ms, bool)
                or not isinstance(last_processed_timestamp_ms, int)
                or last_processed_timestamp_ms <= 0):
            raise ValueError("Invalid last processed candle timestamp")
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        raise ValueError("OKX candle request failed; protection replay blocked")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ValueError("Malformed OKX candle response; protection replay blocked")

    parsed = []
    seen = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) <= 8:
            raise ValueError("Malformed OKX candle row; protection replay blocked")
        try:
            ts = int(str(row[0]))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid OKX candle timestamp") from exc
        if ts <= 0 or str(ts) != str(row[0]) or ts in seen:
            raise ValueError("Invalid or duplicate OKX candle timestamp")
        seen.add(ts)
        high = _positive(row[2], "high")
        low = _positive(row[3], "low")
        if high < low:
            raise ValueError("OKX candle high is below low")
        confirm = str(row[8])
        if confirm not in {"0", "1"}:
            raise ValueError("Invalid OKX candle confirmation flag")
        parsed.append((ts, high, low, confirm == "1"))

    parsed.sort(key=lambda item: item[0])
    if not parsed:
        raise ValueError("OKX returned no candle rows; protection replay blocked")

    first_after_entry = ((entry_timestamp_ms + interval_ms - 1) // interval_ms) * interval_ms
    required = first_after_entry
    if last_processed_timestamp_ms is not None:
        required = max(required, last_processed_timestamp_ms + interval_ms)

    if parsed[-1][0] < required:
        return []
    if parsed[0][0] > required:
        raise ValueError("OKX candle history does not cover the next required protection candle")

    relevant = [item for item in parsed if item[0] >= required]
    for previous, current in zip(relevant, relevant[1:]):
        if current[0] - previous[0] != interval_ms:
            raise ValueError("Gap in OKX candle history; protective evaluation blocked")
    if relevant and relevant[0][0] != required:
        raise ValueError("Missing first required OKX protection candle")

    return [
        {"timestamp_ms": ts, "high": str(high), "low": str(low), "confirmed": True}
        for ts, high, low, confirmed in relevant if confirmed
    ]
