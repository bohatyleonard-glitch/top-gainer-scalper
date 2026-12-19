"""Background backtest job for the dashboard (one at a time, read-only)."""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable

from botko_engine.backtest.engine import TF_MS, WINDOW, JobCancelled, run

DAYS = (3, 5, 7, 10, 14, 21, 30)
BUSY = ("running", "paused")


def fetch_closed_candles(client, instrument: str, bar: str, count: int, *, pause: float = 0.12,
                         tick: Callable[[], None] | None = None) -> list[list]:
    """``count`` newest CLOSED LIVE candles, oldest first (recent + history pages)."""
    from botko_engine.strategy.candles45 import aggregate_45m, is_45m
    if is_45m(bar):
        # OKX has no 45m bar: three 15m candles make one (aligned to the UTC day).
        rows = fetch_closed_candles(client, instrument, "15m", count * 3 + 3, pause=pause, tick=tick)
        merged = [r for r in reversed(aggregate_45m(rows)) if str(r[8]) == "1"]
        return merged[-count:]
    rows = [r for r in (client.get_candles(instrument, bar, 300).get("data") or []) if len(r) > 8 and str(r[8]) == "1"]
    seen = {r[0] for r in rows}
    while len(rows) < count:
        if tick is not None:
            tick()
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
    """One background job at a time; the owner can pause, resume or cancel it."""
    NAME = "Vyhodnotenie"

    def __init__(self, client, *, clock: Callable[[], float] = time.time):
        self.client = client
        self.clock = clock
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._paused = threading.Event()
        self.state: dict[str, Any] = {"status": "idle"}
        self._sim_trades: dict[str, list[dict]] = {}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.state)

    def simulate(self, key: str, **params) -> dict[str, Any]:
        """Account simulation of one strategy / candidate of the last finished job."""
        from botko_engine.backtest.account_sim import simulate
        st = self.snapshot()
        if st.get("status") != "done" or not self._sim_trades:
            raise RuntimeError("Najprv spusti test a počkaj, kým skončí (po reštarte servera treba spustiť znova).")
        if key not in self._sim_trades:
            raise ValueError("Neznáma stratégia / nastavenie.")
        pairs = params.pop("pairs", None)
        trades = self._sim_trades[key]
        if pairs:
            wanted = {str(p).upper() for p in pairs}
            trades = [t for t in trades if t["instrument"] in wanted]
        result = simulate(trades, **params)
        result.update({"key": key, "days": st.get("days"), "timeframe": st.get("timeframe"),
                       "pairs": sorted({t["instrument"] for t in trades})})
        return result

    def _store_result(self, result: dict, missing: list) -> None:
        self._sim_trades = result.pop("_trades", {}) or {}
        self._update(status="done", phase="Hotovo", finished_at_ms=int(self.clock() * 1000),
                     result=result, missing=missing)

    def busy(self) -> bool:
        return self.snapshot().get("status") in BUSY

    def _update(self, **values):
        with self._lock:
            self.state.update(values)

    # ------------------------------------------------------------ control
    def control(self, action: str) -> dict[str, Any]:
        if not self.busy():
            raise RuntimeError(f"{self.NAME} práve nebeží.")
        if action == "pause":
            self._paused.set()
            self._update(status="paused")
        elif action == "resume":
            self._paused.clear()
            self._update(status="running")
        elif action == "cancel":
            self._cancel.set()
            self._paused.clear()
            self._update(phase="Ruším…")
        else:
            raise ValueError("Neznámy príkaz (pause, resume, cancel).")
        return self.snapshot()

    def _tick(self) -> None:
        if self._cancel.is_set():
            raise JobCancelled()
        while self._paused.is_set():
            if self._cancel.is_set():
                raise JobCancelled()
            time.sleep(0.5)
        if self._cancel.is_set():
            raise JobCancelled()

    def _begin(self, state: dict[str, Any]) -> None:
        with self._lock:
            if self.state.get("status") in BUSY:
                raise RuntimeError(f"{self.NAME} už beží.")
            self._cancel.clear()
            self._paused.clear()
            self.state = {"status": "running", "started_at_ms": int(self.clock() * 1000),
                          "phase": "Sťahujem sviečky z OKX", "done": 0, **state}

    def _finish_error(self, exc: Exception) -> None:
        if isinstance(exc, JobCancelled):
            self._update(status="cancelled", phase="Zrušené", finished_at_ms=int(self.clock() * 1000))
        else:   # report, never crash the server
            self._update(status="error", phase="Chyba", error=f"{type(exc).__name__}: {exc}"[:300],
                         finished_at_ms=int(self.clock() * 1000))

    # ------------------------------------------------------------- fetching
    def _fetch(self, instrument: str, bar: str, count: int) -> list[list]:
        return fetch_closed_candles(self.client, instrument, bar, count, tick=self._tick)

    def _fetch_pairs(self, pairs, timeframe, bar, days, missing: list) -> dict:
        count = days * 86_400_000 // TF_MS[str(timeframe).lower()] + WINDOW
        data = {}
        for i, instrument in enumerate(pairs, 1):
            self._tick()
            try:
                candles = self._fetch(instrument, bar, count)
            except JobCancelled:
                raise
            except Exception as exc:
                missing.append(f"{instrument}: {type(exc).__name__}")
                continue
            if len(candles) > WINDOW + 10:
                data[instrument] = candles
            else:
                missing.append(f"{instrument}: málo histórie")
            self._update(done=i, total=len(pairs))
        return data

    def _fetch_feeds(self, data: dict, factories: dict, days: int, missing: list,
                     extra: list[tuple[str, str]] | None = None) -> dict:
        """Extra candle series (4H trend of the pair, BTC for the market filter, ...)."""
        wanted = list(extra or [])
        for factory in factories.values():
            lister = getattr(factory(), "extra_feeds", None)
            if callable(lister):
                for instrument in data:
                    wanted.extend((str(i).upper(), str(b)) for i, b in lister(instrument))
        wanted = list(dict.fromkeys((str(i).upper(), str(b)) for i, b in wanted))
        feeds = {}
        if wanted:
            self._update(phase="Sťahujem sviečky pre trend a filter trhu", done=0, total=len(wanted))
        for n, (instrument, bar) in enumerate(wanted, 1):
            bar_ms = TF_MS.get(bar.lower())
            if bar_ms is None:
                continue
            self._tick()
            try:
                feeds[(instrument, bar.lower())] = self._fetch(instrument, bar, days * 86_400_000 // bar_ms + WINDOW)
            except JobCancelled:
                raise
            except Exception as exc:
                missing.append(f"{instrument} {bar}: {type(exc).__name__}")
            self._update(done=n, total=len(wanted))
        return feeds

    # ----------------------------------------------------------- backtest
    def start(self, *, pairs: list[str], timeframe: str, bar: str, days: int, factories: dict, exit_settings,
              fee_pct: float, market_filter=None, chop_filter=None,
              profile: dict | None = None) -> dict[str, Any]:
        """``profile``: the saved strategy settings this test runs with; the
        dashboard's POUŽIŤ fills exactly these back in."""
        if days not in DAYS:
            raise ValueError("Obdobie musí byť 3, 5, 7, 10, 14, 21 alebo 30 dní.")
        if not pairs:
            raise ValueError("Nie sú žiadne páry na vyhodnotenie.")
        mf = copy.deepcopy(market_filter) if market_filter is not None and market_filter.enabled else None
        cf = copy.deepcopy(chop_filter) if chop_filter is not None and chop_filter.enabled else None
        self._begin({"days": days, "timeframe": timeframe, "pairs": list(pairs), "fee_pct": fee_pct,
                     "total": len(pairs), "market_filter": mf.label() if mf else "",
                     "chop_filter": cf.label() if cf else "", "profile": dict(profile or {})})
        threading.Thread(target=self._job, args=(pairs, timeframe, bar, days, factories, exit_settings, fee_pct, mf, cf),
                         name="botko-backtest", daemon=True).start()
        return self.snapshot()

    def _job(self, pairs, timeframe, bar, days, factories, exit_settings, fee_pct, mf=None, cf=None):
        try:
            missing: list = []
            data = self._fetch_pairs(pairs, timeframe, bar, days, missing)
            extra = [(mf.instrument, mf.timeframe)] if mf else []
            feeds = self._fetch_feeds(data, factories, days, missing, extra)
            self._update(phase="Prehrávam stratégie na histórii", done=0, total=len(data) * len(factories))
            result = run(data, factories, timeframe, exit_settings=exit_settings, fee_pct=fee_pct, feeds=feeds,
                         market_filter_settings=mf, chop_filter_settings=cf, tick=self._tick,
                         progress=lambda done, total: self._update(done=done, total=total))
            self._store_result(result, missing)
        except Exception as exc:
            self._finish_error(exc)


class OptimizerService(BacktestService):
    """Background "Nájdi najlepšie nastavenie" job (one at a time, read-only)."""
    NAME = "Hľadanie"

    def start(self, *, pairs: list[str], timeframe: str, bar: str, days: int, fee_pct: float,
              on_done: Callable[[dict], Any] | None = None) -> dict[str, Any]:
        from botko_engine.backtest.optimizer import candidates
        if days not in DAYS:
            raise ValueError("Obdobie musí byť 3, 5, 7, 10, 14, 21 alebo 30 dní.")
        if not pairs:
            raise ValueError("Nie sú žiadne páry na vyhodnotenie.")
        self._begin({"days": days, "timeframe": timeframe, "pairs": list(pairs), "fee_pct": fee_pct,
                     "candidates": len(candidates(timeframe)), "total": len(pairs)})
        threading.Thread(target=self._optimize_job, args=(pairs, timeframe, bar, days, fee_pct, on_done),
                         name="botko-optimizer", daemon=True).start()
        return self.snapshot()

    def _optimize_job(self, pairs, timeframe, bar, days, fee_pct, on_done):
        from botko_engine.backtest.optimizer import candidates, make_strategy, optimize
        from botko_engine.strategy.market_filter import (
            FILTER_INDICATORS, FILTER_INSTRUMENT, FILTER_TIMEFRAMES, TrendSeries,
        )
        try:
            missing: list = []
            data = self._fetch_pairs(pairs, timeframe, bar, days, missing)
            factories = {c["id"]: (lambda c=c: make_strategy(c)[0]) for c in candidates(timeframe)}
            extra = [(FILTER_INSTRUMENT, tf) for tf in FILTER_TIMEFRAMES]
            feeds = self._fetch_feeds(data, factories, days, missing, extra)
            filters = {}
            for ind in FILTER_INDICATORS:
                for tf in FILTER_TIMEFRAMES:
                    if (FILTER_INSTRUMENT, tf.lower()) in feeds:
                        series = TrendSeries(feeds[(FILTER_INSTRUMENT, tf.lower())], tf, 50, ind)
                        filters[series.label()] = series
            self._update(phase="Skúšam nastavenia na histórii", done=0, total=1)
            from botko_engine.backtest.optimizer import CHOP_LEN
            from botko_engine.strategy.chop_filter import AdxSeries
            chop = {pair: AdxSeries(rows, timeframe, CHOP_LEN) for pair, rows in data.items() if rows}
            result = optimize(data, timeframe, feeds=feeds, fee_pct=fee_pct, filters=filters, tick=self._tick,
                              chop=chop,
                              progress=lambda done, total: self._update(done=done, total=total))
            self._store_result(result, missing)
            if on_done:
                try:
                    on_done(self.snapshot())
                except Exception:
                    pass
        except Exception as exc:
            self._finish_error(exc)
