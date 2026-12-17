"""Direct OKX EEA REST connector with DEMO-only private execution safeguards.

Public market-data reads and private account reads are supported. The only
mutating operation currently exposed is the explicitly guarded DEMO SPOT
limit-IOC order call; LIVE mode is rejected by configuration and client guards.
"""
import base64
import hashlib
import hmac
import threading
import time
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import requests

from botko_engine.config import Settings


class OKXError(RuntimeError):
    """An HTTP, transport, or OKX application-level error."""


class OKXClient:
    def __init__(
        self, settings: Settings, session: requests.Session | None = None, timeout: float = 10.0,
        *, min_request_interval: float = 0.10, max_retries: int = 2,
    ):
        if settings.mode != "DEMO":
            raise ValueError("Only DEMO mode is supported in this Botko Engine build.")
        self.settings = settings
        self.session = session or requests.Session()
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if min_request_interval < 0:
            raise ValueError("min_request_interval cannot be negative")
        if not 0 <= max_retries <= 5:
            raise ValueError("max_retries must be between 0 and 5")
        self.timeout = timeout
        self.min_request_interval = min_request_interval
        self.max_retries = max_retries
        self._rate_limit_lock = threading.Lock()
        self._next_request_at = 0.0
        self._instrument_cache: tuple[float, frozenset[str]] | None = None
        self._instrument_cache_lock = threading.Lock()
        self._instrument_cache_ttl = 60.0
        self._account_instrument_cache: tuple[float, frozenset[str]] | None = None

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _signature(self, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        message = f"{timestamp}{method.upper()}{request_path}{body}"
        digest = hmac.new(self.settings.secret.encode(), message.encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _wait_for_request_slot(self) -> None:
        """Apply a conservative per-client request pace across all OKX endpoints."""
        with self._rate_limit_lock:
            now = time.monotonic()
            wait_for = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + self.min_request_interval
        if wait_for:
            time.sleep(wait_for)

    @staticmethod
    def _retry_after_seconds(response) -> float | None:
        try:
            value = response.headers.get("Retry-After")
            return max(0.0, float(value)) if value is not None else None
        except (AttributeError, TypeError, ValueError):
            return None

    def _request(
        self, method: str, path: str, *, params: dict | None = None, private: bool = False,
        body: dict | None = None,
    ) -> dict:
        method = method.upper()
        query = f"?{urlencode(params)}" if params else ""
        request_path = f"{path}{query}"
        body_text = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body is not None else ""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if private:
            self.settings.require_credentials()
            timestamp = self._timestamp()
            headers.update({
                "OK-ACCESS-KEY": self.settings.api_key,
                "OK-ACCESS-SIGN": self._signature(timestamp, method, request_path, body_text),
                "OK-ACCESS-TIMESTAMP": timestamp,
                "OK-ACCESS-PASSPHRASE": self.settings.passphrase,
                # Required on every private DEMO request. Never inferred from credentials.
                "x-simulated-trading": "1",
            })

        # Only GET calls are retried. Mutating requests are sent once because a
        # timeout can leave the exchange outcome uncertain; blindly retrying may duplicate orders.
        retryable_method = method == "GET"
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1 if retryable_method else 1):
            self._wait_for_request_slot()
            try:
                response = self.session.request(
                    method, self.settings.okx_base_url + request_path,
                    headers=headers, data=body_text if body is not None else None, timeout=self.timeout,
                )
                raw_status = getattr(response, "status_code", 200)
                status = raw_status if isinstance(raw_status, int) else 200
                if status == 429 or status >= 500:
                    if retryable_method and attempt < self.max_retries:
                        delay = self._retry_after_seconds(response)
                        time.sleep(delay if delay is not None else min(0.5 * (2 ** attempt), 4.0))
                        continue
                response.raise_for_status()
                payload = response.json()
            except requests.RequestException as exc:
                last_error = exc
                if retryable_method and attempt < self.max_retries:
                    time.sleep(min(0.5 * (2 ** attempt), 4.0))
                    continue
                raise OKXError(f"OKX transport/HTTP error: {exc}") from exc
            except ValueError as exc:
                raise OKXError("OKX returned a non-JSON response.") from exc

            if not isinstance(payload, dict):
                raise OKXError("OKX returned an unexpected response shape.")
            code = str(payload.get("code", "0"))
            if code != "0":
                # OKX 50011 is rate-limit exceeded; 50013 is system busy.
                if retryable_method and code in {"50011", "50013"} and attempt < self.max_retries:
                    time.sleep(min(0.5 * (2 ** attempt), 4.0))
                    continue
                raise OKXError(f"OKX API error {payload.get('code')}: {payload.get('msg', 'unknown error')}")
            return payload

        raise OKXError(f"OKX request failed after retries: {last_error or 'temporary server error'}")

    def get_server_time(self) -> dict:
        """Read OKX server time for connectivity diagnostics."""
        return self._request("GET", "/api/v5/public/time")

    def health_check(self) -> dict:
        """Return a non-sensitive connectivity status; never includes API credentials."""
        started = time.monotonic()
        try:
            payload = self.get_server_time()
            data = payload.get("data")
            if not isinstance(data, list) or not data or "ts" not in data[0]:
                raise OKXError("OKX server-time response is incomplete.")
            return {
                "ok": True,
                "mode": "DEMO",
                "region": "EEA",
                "server_time_ms": str(data[0]["ts"]),
                "latency_ms": round((time.monotonic() - started) * 1000, 2),
                "message": "OKX EEA API is reachable.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "mode": "DEMO",
                "region": "EEA",
                "latency_ms": round((time.monotonic() - started) * 1000, 2),
                "message": str(exc),
            }

    def get_allowed_usdc_spot_pairs(self, *, force_refresh: bool = False) -> frozenset[str]:
        """Return currently live EEA SPOT instruments whose quote currency is USDC."""
        now = time.monotonic()
        with self._instrument_cache_lock:
            if (not force_refresh and self._instrument_cache
                    and now - self._instrument_cache[0] < self._instrument_cache_ttl):
                return self._instrument_cache[1]
        payload = self._request("GET", "/api/v5/public/instruments", params={"instType": "SPOT"})
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise OKXError("OKX instruments returned an invalid data collection.")
        allowed = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            inst_id = str(row.get("instId") or "").upper()
            quote_ccy = str(row.get("quoteCcy") or "").upper()
            state = str(row.get("state") or "").lower()
            inst_type = str(row.get("instType") or "SPOT").upper()
            if (inst_type == "SPOT" and quote_ccy == "USDC" and state == "live"
                    and inst_id.endswith("-USDC")):
                allowed.add(inst_id)
        result = frozenset(allowed)
        with self._instrument_cache_lock:
            self._instrument_cache = (time.monotonic(), result)
        return result

    def is_allowed_usdc_spot_pair(self, instrument: str, *, force_refresh: bool = False) -> bool:
        return str(instrument or "").upper() in self.get_allowed_usdc_spot_pairs(force_refresh=force_refresh)

    def get_account_allowed_usdc_spot_pairs(self, *, force_refresh: bool = False) -> frozenset[str]:
        """Return the intersection of public EEA listings and account-enabled USDC SPOT instruments.

        Fail closed: the private account response must explicitly advertise USDC in
        tradeQuoteCcyList and quoteCcy must be USDC. This deliberately does not infer
        eligibility from a symbol suffix or from the public listing alone.
        """
        now = time.monotonic()
        with self._instrument_cache_lock:
            if (not force_refresh and self._account_instrument_cache
                    and now - self._account_instrument_cache[0] < self._instrument_cache_ttl):
                return self._account_instrument_cache[1]

        public_allowed = self.get_allowed_usdc_spot_pairs(force_refresh=force_refresh)
        payload = self._request(
            "GET", "/api/v5/account/instruments", params={"instType": "SPOT"}, private=True,
        )
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise OKXError("OKX account instruments returned an invalid data collection.")

        account_allowed: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            inst_id = str(row.get("instId") or "").upper()
            inst_type = str(row.get("instType") or "SPOT").upper()
            quote_ccy = str(row.get("quoteCcy") or "").upper()
            quote_options = row.get("tradeQuoteCcyList")
            if not isinstance(quote_options, list):
                continue
            normalized_quotes = {str(value).upper() for value in quote_options}
            if (inst_type == "SPOT" and inst_id in public_allowed
                    and quote_ccy == "USDC" and "USDC" in normalized_quotes):
                account_allowed.add(inst_id)

        result = frozenset(account_allowed)
        with self._instrument_cache_lock:
            self._account_instrument_cache = (time.monotonic(), result)
        return result

    def is_account_allowed_usdc_spot_pair(self, instrument: str, *, force_refresh: bool = False) -> bool:
        return str(instrument or "").upper() in self.get_account_allowed_usdc_spot_pairs(
            force_refresh=force_refresh,
        )

    def require_account_allowed_usdc_spot_pair(self, instrument: str) -> str:
        normalized = str(instrument or "").upper()
        if not normalized or not self.is_account_allowed_usdc_spot_pair(normalized):
            raise ValueError(
                f"Instrument {instrument!r} is not enabled for this OKX DEMO account as EEA SPOT/USDC."
            )
        return normalized

    def require_allowed_usdc_spot_pair(self, instrument: str) -> str:
        normalized = str(instrument or "").upper()
        if not normalized or not self.is_allowed_usdc_spot_pair(normalized):
            raise ValueError(
                f"Instrument {instrument!r} is not currently enabled as an EEA OKX SPOT/USDC pair."
            )
        return normalized

    def get_spot_tickers(self) -> dict:
        """Return public OKX SPOT tickers for liquidity ranking; caller applies account allowlist."""
        return self._request("GET", "/api/v5/market/tickers", params={"instType": "SPOT"})

    def get_ticker(self, instrument: str) -> dict:
        instrument = self.require_allowed_usdc_spot_pair(instrument)
        return self._request("GET", "/api/v5/market/ticker", params={"instId": instrument})

    def get_candles(self, instrument: str, bar: str = "15m", limit: int = 100) -> dict:
        instrument = self.require_allowed_usdc_spot_pair(instrument)
        if not 1 <= int(limit) <= 300:
            raise ValueError("Candle limit must be between 1 and 300.")
        return self._request("GET", "/api/v5/market/candles", params={"instId": instrument, "bar": bar, "limit": int(limit)})

    def get_history_candles(
        self, instrument: str, bar: str = "15m", limit: int = 300,
        after: int | None = None,
    ) -> dict:
        """Read one page of historical EEA SPOT/USDC candles (newest-first)."""
        instrument = self.require_account_allowed_usdc_spot_pair(instrument)
        if isinstance(limit, bool) or not 1 <= int(limit) <= 300:
            raise ValueError("Historical candle page size must be between 1 and 300.")
        params = {"instId": instrument, "bar": str(bar), "limit": int(limit)}
        if after is not None:
            if isinstance(after, bool) or int(after) <= 0:
                raise ValueError("Historical candle cursor must be a positive timestamp.")
            params["after"] = str(int(after))
        return self._request(
            "GET", "/api/v5/market/history-candles", params=params,
        )

    def fetch_historical_candles(
        self, instrument: str, *, bar: str = "15m",
        since_ms: int, until_ms: int | None = None,
        page_size: int = 300, max_pages: int = 200,
        max_candles: int = 50_000,
    ) -> list[list[str]]:
        """Fetch a complete confirmed history window, oldest-first, or fail closed."""
        now_ms = int(time.time() * 1000)
        if isinstance(since_ms, bool) or not isinstance(since_ms, int) or since_ms <= 0:
            raise ValueError("since_ms must be a positive integer timestamp.")
        end_ms = now_ms if until_ms is None else until_ms
        if isinstance(end_ms, bool) or not isinstance(end_ms, int) or end_ms <= since_ms:
            raise ValueError("until_ms must be an integer later than since_ms.")
        if end_ms > now_ms + 5_000:
            raise ValueError("Historical candle end time cannot be in the future.")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 500:
            raise ValueError("max_pages must be between 1 and 500.")
        if isinstance(max_candles, bool) or not 1 <= int(max_candles) <= 100_000:
            raise ValueError("max_candles must be between 1 and 100000.")

        collected = {}
        cursor = None
        reached_start = False
        for page_number in range(int(max_pages)):
            payload = self.get_history_candles(
                instrument, bar=bar, limit=page_size, after=cursor,
            )
            if not isinstance(payload, dict) or str(payload.get("code")) != "0":
                raise OKXError("OKX historical candle request failed.")
            rows = payload.get("data")
            if not isinstance(rows, list):
                raise OKXError("OKX historical candle response has invalid data.")
            if not rows:
                break

            timestamps = []
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) < 9:
                    raise OKXError("OKX historical candle row is malformed.")
                try:
                    ts = int(str(row[0]))
                    o, h, low, close = (Decimal(str(row[i])) for i in (1, 2, 3, 4))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise OKXError("OKX historical candle contains invalid OHLC values.") from exc
                if (ts <= 0 or str(ts) != str(row[0]) or
                        any(not value.is_finite() or value <= 0 for value in (o, h, low, close)) or
                        h < max(o, low, close) or low > min(o, h, close) or
                        str(row[8]) not in {"0", "1"}):
                    raise OKXError("OKX historical candle failed timestamp/OHLC validation.")
                timestamps.append(ts)
                if since_ms <= ts <= end_ms and str(row[8]) == "1":
                    collected[ts] = [str(value) for value in row]
            if timestamps != sorted(timestamps, reverse=True) or len(set(timestamps)) != len(timestamps):
                raise OKXError("OKX historical candle page is not strictly newest-first.")
            oldest = min(timestamps)
            if oldest <= since_ms:
                reached_start = True
                break
            if cursor is not None and oldest >= cursor:
                raise OKXError("OKX historical candle pagination did not move backwards.")
            cursor = oldest
            if len(collected) > max_candles:
                raise OKXError("Historical candle window exceeds configured safety limit.")
            if len(rows) < int(page_size):
                break
            time.sleep(0.11)

        if not reached_start:
            raise OKXError("OKX did not return the complete requested historical candle window.")
        result = [collected[ts] for ts in sorted(collected)]
        if not result:
            raise OKXError("OKX returned no confirmed candles for the requested window.")
        interval_ms = {
            "1m": 60_000, "3m": 180_000, "5m": 300_000,
            "15m": 900_000, "30m": 1_800_000,
            "1H": 3_600_000, "2H": 7_200_000, "4H": 14_400_000,
        }.get(str(bar))
        if interval_ms is not None:
            timestamps = [int(row[0]) for row in result]
            if any(
                current - previous != interval_ms
                for previous, current in zip(timestamps, timestamps[1:])
            ):
                raise OKXError("Historical candle window contains gaps; backtest is unsafe.")
        return result

    def get_account_config(self) -> dict:
        """Read account configuration, including the configured SPOT fee currency mode.

        OKX feeType: 0 charges fees in the currency received from the trade;
        1 charges fees in the quote currency for SPOT. This is read-only and
        never changes the account configuration.
        """
        payload = self._request("GET", "/api/v5/account/config", private=True)
        rows = payload.get("data")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise OKXError("OKX account config returned an ambiguous response.")
        fee_type = str(rows[0].get("feeType") or "")
        if fee_type not in {"0", "1"}:
            raise OKXError("OKX account config is missing a recognized SPOT feeType.")
        return payload

    def get_spot_trade_fee_rates(self, instrument: str) -> dict:
        """Read the account's fee schedule for one account-enabled EEA SPOT/USDC pair."""
        instrument = self.require_account_allowed_usdc_spot_pair(instrument)
        payload = self._request(
            "GET", "/api/v5/account/trade-fee",
            params={"instType": "SPOT", "instId": instrument}, private=True,
        )
        rows = payload.get("data")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise OKXError("OKX SPOT trade-fee returned an ambiguous response.")
        row = rows[0]
        if str(row.get("instType") or "").upper() != "SPOT":
            raise OKXError("OKX trade-fee response is not for SPOT.")
        # Current OKX responses use feeGroup; legacy maker/taker fields may
        # also be present. Keep the raw schedule for audit; sizing must not
        # infer an executable fee from an unknown/multiple fee-group mapping.
        fee_groups = row.get("feeGroup")
        has_legacy_rates = "maker" in row or "taker" in row
        if not isinstance(fee_groups, list) and not has_legacy_rates:
            raise OKXError("OKX trade-fee response contains no recognized fee schedule.")
        return payload

    def get_spot_fee_profile(self, instrument: str) -> dict:
        """Read-only snapshot of fee currency mode and SPOT fee rates.

        No order sizing decisions are made here. Actual fill fee/feeCcy remains
        the accounting source of truth.
        """
        instrument = self.require_account_allowed_usdc_spot_pair(instrument)
        config = self.get_account_config()
        rates = self.get_spot_trade_fee_rates(instrument)
        fee_type = str(config["data"][0]["feeType"])
        return {
            "mode": "DEMO",
            "instrument": instrument,
            "fee_type": fee_type,
            "fee_currency_policy": (
                "received_currency" if fee_type == "0" else "quote_currency"
            ),
            # For SPOT SELL, feeType=0 means the currency received (the quote
            # asset); feeType=1 explicitly means quote currency. This is a
            # descriptive account-policy field only: confirmed fill feeCcy
            # remains authoritative and this snapshot does not authorize sizing.
            "sell_fee_currency_policy": "quote_currency",
            "sell_fee_currency": instrument.split("-", 1)[1],
            "account_config": config["data"][0],
            "trade_fee": rates["data"][0],
            "sizing_authorized": False,
            "note": "Read-only fee snapshot; confirmed fill feeCcy remains authoritative.",
        }

    def get_balance(self, currency: str | None = None) -> dict:
        params = {"ccy": currency.upper()} if currency else None
        return self._request("GET", "/api/v5/account/balance", params=params, private=True)

    def get_instrument_rules(self, instrument: str) -> dict:
        instrument = self.require_account_allowed_usdc_spot_pair(instrument)
        payload = self._request("GET", "/api/v5/public/instruments", params={"instType": "SPOT", "instId": instrument})
        rows = payload.get("data") or []
        if len(rows) != 1:
            raise OKXError("OKX nevrátilo jednoznačné pravidlá instrumentu.")
        row = rows[0]
        if str(row.get("state") or "").lower() != "live" or str(row.get("quoteCcy") or "").upper() != "USDC":
            raise OKXError("Instrument už nie je aktívny EEA SPOT/USDC pár.")
        return row

    def place_limit_ioc_order(self, instrument: str, side: str, size: str, price: str, client_order_id: str) -> dict:
        """Submit one DEMO cash-SPOT limit IOC order. Never retries POST."""
        instrument = self.require_account_allowed_usdc_spot_pair(instrument)
        side = str(side or "").lower()
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if not client_order_id or len(client_order_id) > 32:
            raise ValueError("A valid unique clOrdId is required")
        if not size or not price:
            raise ValueError("size and price are required")
        body = {"instId": instrument, "tdMode": "cash", "side": side, "ordType": "limit",
                "sz": str(size), "px": str(price), "tif": "ioc", "clOrdId": client_order_id}
        return self._request("POST", "/api/v5/trade/order", private=True, body=body)

    def get_asset_history_page(self, kind: str, *, after: str | None = None, limit: int = 100) -> dict:
        if kind not in {"deposit", "withdrawal"}:
            raise ValueError("kind must be deposit or withdrawal")
        if not 1 <= int(limit) <= 100:
            raise ValueError("asset history limit must be between 1 and 100")
        params = {"limit": str(int(limit))}
        if after:
            params["after"] = after
        endpoint = "/api/v5/asset/deposit-history" if kind == "deposit" else "/api/v5/asset/withdrawal-history"
        return self._request("GET", endpoint, params=params, private=True)

    def get_order(self, instrument: str, order_id: str) -> dict:
        if not instrument or not order_id:
            raise ValueError("instrument and order_id are required")
        return self._request("GET", "/api/v5/trade/order", params={"instId": instrument, "ordId": order_id}, private=True)

    def get_order_by_client_id(self, instrument: str, client_order_id: str) -> dict:
        instrument = self.require_account_allowed_usdc_spot_pair(instrument)
        if not client_order_id:
            raise ValueError("client_order_id is required")
        return self._request("GET", "/api/v5/trade/order", params={"instId": instrument, "clOrdId": client_order_id}, private=True)

    def get_fills_history_page(
        self, *, instrument: str | None = None, order_id: str | None = None,
        after: str | None = None, begin: str | None = None, limit: int = 100,
    ) -> dict:
        """Fetch one OKX SPOT fills-history page (maximum 100 records)."""
        if not 1 <= int(limit) <= 100:
            raise ValueError("fills-history limit must be between 1 and 100")
        params: dict[str, str] = {"instType": "SPOT", "limit": str(int(limit))}
        if instrument:
            params["instId"] = instrument
        if order_id:
            params["ordId"] = order_id
        if after:
            params["after"] = after
        if begin:
            params["begin"] = begin
        return self._request("GET", "/api/v5/trade/fills-history", params=params, private=True)

    def get_fills_history(
        self, *, instrument: str | None = None, order_id: str | None = None,
        limit: int = 100, max_pages: int = 100,
    ) -> list[dict]:
        """Fetch all pages; fail closed rather than returning an incomplete history."""
        if not 1 <= int(max_pages) <= 1000:
            raise ValueError("max_pages must be between 1 and 1000")
        collected: list[dict] = []
        seen_trade_ids: set[str] = set()
        after: str | None = None
        for _ in range(max_pages):
            page = self.get_fills_history_page(
                instrument=instrument, order_id=order_id, after=after, limit=limit,
            )
            rows = page.get("data") or []
            if not isinstance(rows, list):
                raise OKXError("OKX fills-history returned invalid data collection")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                trade_id = str(row.get("tradeId") or "")
                if not trade_id:
                    raise OKXError("OKX fills-history row is missing tradeId; refusing incomplete accounting data")
                if trade_id not in seen_trade_ids:
                    seen_trade_ids.add(trade_id)
                    collected.append(row)
            if len(rows) < int(limit):
                return collected
            next_after = str(rows[-1].get("billId") or "") if rows else ""
            if not next_after or next_after == after:
                raise OKXError("OKX fills-history pagination did not advance; refusing incomplete result")
            after = next_after
        raise OKXError(f"OKX fills-history exceeded safety limit ({max_pages} pages); result is incomplete")

    def get_fills_for_order(self, instrument: str, order_id: str, *, max_pages: int = 100) -> list[dict]:
        if not instrument or not order_id:
            raise ValueError("instrument and order_id are required")
        return self.get_fills_history(instrument=instrument, order_id=order_id, max_pages=max_pages)

