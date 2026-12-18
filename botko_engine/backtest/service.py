"""Background backtest job for the dashboard (one at a time, read-only)."""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable

from botko_engine.backtest.engine import TF_MS, WINDOW, run

DAYS = (3, 7, 14)


def fetch_closed_candles(client, instrument: str, bar: str, count: int, *, pause: float = 0.12) -> list[list]:
    """``count`` newest CLOSED LIVE candles, oldest first (recent + history pages)."""
    rows = [r for r in (client.get_candles(instrument, bar, 300).get("data") or []) if len(r) > 8 and str(r[8]) == "1"]
    seen = {r[0] for r in rows}
    while len(rows) < count:
        oldest = min(int(r[0]) for r in rows) if rows else None
        time.sleep(pause)   # OKX history-candles: 20 requests / 2 s
        page = client.get_history_candles(instrument, bar, after=str(oldest) if oldest else None, limit=100).get("data") or []
        fresh = [r for r in page if r[0] not in seen and (len(r) <= 8 or str(r[8]) == "1")]
        if not fresh:
            break
        rows.extend(fresh)
        seen.update(r[0] for r in fresh)
    rows.sort(key=lambda r: int(r[0]))
    return rows[-count:]


class BacktestService:
    def __init__(self, client, *, clock: Callable[[], float] = time.time):
        self.client = client
        self.clock = clock
        self._lock = threading.Lock()
        self.state: dict[str, Any] = {"status": "idle"}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.state)

    def start(self, *, pairs: list[str], timeframe: str, bar: str, days: int, factories: dict, exit_settings,
              fee_pct: float) -> dict[str, Any]:
        if days not in DAYS:
            raise ValueError("Obdobie musí byť 3, 7 alebo 14 dní.")
        if not pairs:
            raise ValueError("Nie sú žiadne páry na vyhodnotenie.")
        with self._lock:
            if self.state.get("status") == "running":
                raise RuntimeError("Vyhodnotenie už beží.")
            self.state = {"status": "running", "started_at_ms": int(self.clock() * 1000), "days": days,
                          "timeframe": timeframe, "pairs": list(pairs), "fee_pct": fee_pct,
                          "phase": "Sťahujem sviečky z OKX", "done": 0, "total": len(pairs)}
        threading.Thread(target=self._job, args=(pairs, timeframe, bar, days, factories, exit_settings, fee_pct),
                         name="botko-backtest", daemon=True).start()
        return self.snapshot()

    def _update(self, **values):
        with self._lock:
            self.state.update(values)

    def _fetch_feeds(self, data: dict, factories: dict, days: int, missing: list) -> dict:
        """Extra candle series (e.g. 4H trend of the pair and BTC) some strategies read."""
        wanted = []
        for factory in factories.values():
            lister = getattr(factory(), "extra_feeds", None)
            if callable(lister):
                for instrument in data:
                    wanted.extend((str(i).upper(), str(b)) for i, b in lister(instrument))
        wanted = list(dict.fromkeys(wanted))
        feeds = {}
        if wanted:
            self._update(phase="Sťahujem sviečky pre trend", done=0, total=len(wanted))
        for n, (instrument, bar) in enumerate(wanted, 1):
            bar_ms = TF_MS.get(bar.lower())
            if bar_ms is None:
                continue
            try:
                feeds[(instrument, bar.lower())] = fetch_closed_candles(
                    self.client, instrument, bar, days * 86_400_000 // bar_ms + WINDOW)
            except Exception as exc:
                missing.append(f"{instrument} {bar}: {type(exc).__name__}")
            self._update(done=n, total=len(wanted))
        return feeds

    def _fetch_pairs(self, pairs, timeframe, bar, days, missing: list) -> dict:
        count = days * 86_400_000 // TF_MS[str(timeframe).lower()] + WINDOW
        data = {}
        for i, instrument in enumerate(pairs, 1):
            try:
                candles = fetch_closed_candles(self.client, instrument, bar, count)
            except Exception as exc:
                missing.append(f"{instrument}: {type(exc).__name__}")
                continue
            if len(candles) > WINDOW + 10:
                data[instrument] = candles
            else:
                missing.append(f"{instrument}: málo histórie")
            self._update(done=i, total=len(pairs))
        return data

    def _job(self, pairs, timeframe, bar, days, factories, exit_settings, fee_pct):
        try:
            missing: list = []
            data = self._fetch_pairs(pairs, timeframe, bar, days, missing)
            feeds = self._fetch_feeds(data, factories, days, missing)
            self._update(phase="Prehrávam stratégie na histórii", done=0, total=len(data) * len(factories))
            result = run(data, factories, timeframe, exit_settings=exit_settings, fee_pct=fee_pct, feeds=feeds,
                         progress=lambda done, total: self._update(done=done, total=total))
            self._update(status="done", phase="Hotovo", finished_at_ms=int(self.clock() * 1000),
                         result=result, missing=missing)
        except Exception as exc:   # report, never crash the server
            self._update(status="error", phase="Chyba", error=f"{type(exc).__name__}: {exc}"[:300],
                         finished_at_ms=int(self.clock() * 1000))


class OptimizerService(BacktestService):
    """Background "Nájdi najlepšie nastavenie" job (one at a time, read-only)."""

    def start(self, *, pairs: list[str], timeframe: str, bar: str, days: int, fee_pct: float,
              on_done: Callable[[dict], Any] | None = None) -> dict[str, Any]:
        from botko_engine.backtest.optimizer import candidates
        if days not in DAYS:
            raise ValueError("Obdobie musí byť 3, 7 alebo 14 dní.")
        if not pairs:
            raise ValueError("Nie sú žiadne páry na vyhodnotenie.")
        with self._lock:
            if self.state.get("status") == "running":
                raise RuntimeError("Hľadanie už beží.")
            self.state = {"status": "running", "started_at_ms": int(self.clock() * 1000), "days": days,
                          "timeframe": timeframe, "pairs": list(pairs), "fee_pct": fee_pct,
                          "candidates": len(candidates(timeframe)),
                          "phase": "Sťahujem sviečky z OKX", "done": 0, "total": len(pairs)}
        threading.Thread(target=self._optimize_job, args=(pairs, timeframe, bar, days, fee_pct, on_done),
                         name="botko-optimizer", daemon=True).start()
        return self.snapshot()

    def _optimize_job(self, pairs, timeframe, bar, days, fee_pct, on_done):
        from botko_engine.backtest.optimizer import candidates, make_strategy, optimize
        try:
            missing: list = []
            data = self._fetch_pairs(pairs, timeframe, bar, days, missing)
            factories = {c["id"]: (lambda c=c: make_strategy(c)[0]) for c in candidates(timeframe)}
            feeds = self._fetch_feeds(data, factories, days, missing)
            self._update(phase="Skúšam nastavenia na histórii", done=0, total=1)
            result = optimize(data, timeframe, feeds=feeds, fee_pct=fee_pct,
                              progress=lambda done, total: self._update(done=done, total=total))
            self._update(status="done", phase="Hotovo", finished_at_ms=int(self.clock() * 1000),
                         result=result, missing=missing)
            if on_done:
                try:
                    on_done(self.snapshot())
                except Exception:
                    pass
        except Exception as exc:   # report, never crash the server
            self._update(status="error", phase="Chyba", error=f"{type(exc).__name__}: {exc}"[:300],
                         finished_at_ms=int(self.clock() * 1000))
