"""Public-only OKX historical candle downloader. No API credentials are used."""
from __future__ import annotations

import time
import requests

BASE_URL = "https://www.okx.com"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "APEX-Backtest/1.0", "Accept": "application/json"})


def fetch_history_candles(inst_id: str, bar: str = "15m", days: int = 90) -> list[list]:
    """Fetch completed historical candles from OKX, oldest to newest."""
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(days) * 24 * 60 * 60 * 1000
    cursor = str(end_ms + 1)
    collected: dict[int, list] = {}
    pages = 0

    while pages < 500:
        params = {"instId": inst_id, "bar": bar, "after": cursor, "limit": "300"}
        response = SESSION.get(
            f"{BASE_URL}/api/v5/market/history-candles",
            params=params,
            timeout=20,
        )
        if response.status_code == 429:
            time.sleep(2.0)
            continue
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"OKX {inst_id}: {payload.get('msg') or payload.get('code')}")
        batch = payload.get("data") or []
        if not batch:
            break

        timestamps = []
        for candle in batch:
            ts = int(candle[0])
            if ts >= start_ms and str(candle[8]) == "1":
                collected[ts] = candle
            timestamps.append(ts)

        oldest = min(timestamps)
        pages += 1
        if oldest <= start_ms:
            break
        next_cursor = str(oldest)
        if next_cursor == cursor:
            break
        cursor = next_cursor
        time.sleep(0.11)  # below OKX history-candles rate limit

    rows = [collected[k] for k in sorted(collected)]
    if len(rows) < 100:
        raise RuntimeError(f"{inst_id}: OKX returned only {len(rows)} completed candles.")
    return rows
