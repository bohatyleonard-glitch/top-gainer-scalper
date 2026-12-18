"""Direct OKX REST connector. Only public and private read-only calls are exposed."""
import base64
import hashlib
import hmac
import threading
import time
import json
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests

from botko_engine.config import Settings


class OKXError(RuntimeError):
    """An HTTP, transport, or OKX application-level error.

    ``code`` is set only when OKX itself answered with a non-zero application
    code. For order placement that means the exchange definitively did not
    accept the order, unlike a timeout or HTTP failure whose outcome is unknown.
    """

    def __init__(self, message: str = "", *, code: str | None = None):
        super().__init__(message)
        self.code = code

# Order POSTs carry this request deadline; OKX rejects a request received later.
ORDER_REQUEST_EXPIRY_MS = 15_000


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
        body: dict | None = None, demo_market: bool = False,
    ) -> dict:
        method = method.upper()
        query = f"?{urlencode(params)}" if params else ""
        request_path = f"{path}{query}"
        body_text = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body is not None else ""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if demo_market and not private:
            # Public market data of the DEMO environment (its own order book).
            # Without this header OKX returns LIVE market data.
            headers["x-simulated-trading"] = "1"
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
            if method == "POST" and path == "/api/v5/trade/order":
                # A delayed/retransmitted order request must never execute late.
                # This bounds the window in which an unknown POST can still appear.
                headers["expTime"] = str(int(time.time() * 1000) + ORDER_REQUEST_EXPIRY_MS)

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
                # Batch-style answers (code 1/2) carry the real reason per row
                # (sCode / sMsg, e.g. 51008 insufficient balance). Show it.
                details = []
                for row in payload.get("data") or []:
                    if isinstance(row, dict) and str(row.get("sCode") or "0") != "0":
                        details.append(f"{row.get('sCode')} {str(row.get('sMsg') or '').strip()}".strip())
                detail = f" [{'; '.join(details)[:300]}]" if details else ""
                raise OKXError(
                    f"OKX API error {payload.get('code')}: {payload.get('msg', 'unknown error')}{detail}",
                    code=code,
                )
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

    def get_ticker(self, instrument: str, *, demo: bool = False) -> dict:
        """LIVE ticker by default (signals, valuation); ``demo=True`` reads the DEMO order book."""
        instrument = self.require_allowed_usdc_spot_pair(instrument)
        return self._request("GET", "/api/v5/market/ticker", params={"instId": instrument}, demo_market=demo)

    def get_history_candles(self, instrument: str, bar: str = "15m", *, after: str | None = None,
                            limit: int = 100) -> dict:
        """Older LIVE candles (newest first), before the ``after`` timestamp. Read-only."""
        instrument = self.require_allowed_usdc_spot_pair(instrument)
        if not 1 <= int(limit) <= 100:
            raise ValueError("History candle limit must be between 1 and 100.")
        params = {"instId": instrument, "bar": bar, "limit": int(limit)}
        if after:
            params["after"] = str(after)
        return self._request("GET", "/api/v5/market/history-candles", params=params)

    def get_spot_tickers(self, *, demo: bool = False) -> dict:
        """All SPOT tickers in one request: LIVE by default, ``demo=True`` the DEMO books."""
        return self._request("GET", "/api/v5/market/tickers", params={"instType": "SPOT"}, demo_market=demo)

    def get_candles(self, instrument: str, bar: str = "15m", limit: int = 100) -> dict:
        instrument = self.require_allowed_usdc_spot_pair(instrument)
        if not 1 <= int(limit) <= 300:
            raise ValueError("Candle limit must be between 1 and 300.")
        return self._request("GET", "/api/v5/market/candles", params={"instId": instrument, "bar": bar, "limit": int(limit)})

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
        # OKX v5 has no time-in-force field: immediate-or-cancel is its own ordType
        # ("ioc" = limit price, unfilled rest cancelled at once). A plain "limit"
        # would rest in the book and could fill minutes later at a stale price.
        body = {"instId": instrument, "tdMode": "cash", "side": side, "ordType": "ioc",
                "sz": str(size), "px": str(price), "clOrdId": client_order_id}
        return self._request("POST", "/api/v5/trade/order", private=True, body=body)

    def get_account_bills_page(
        self, *, after: str | None = None, limit: int = 100,
        ccy: str | None = None, begin: str | None = None,
        end: str | None = None, inst_type: str | None = None,
        bill_type: str | None = None,
    ) -> dict:
        """Fetch one page of account bills from the last 3 months."""
        if not 1 <= int(limit) <= 100:
            raise ValueError("account bills limit must be between 1 and 100")
        params = {"limit": str(int(limit))}
        if after:
            params["after"] = str(after)
        if ccy:
            normalized_ccy = str(ccy).strip().upper()
            if not (2 <= len(normalized_ccy) <= 12 and normalized_ccy.isalnum()):
                raise ValueError("account bills currency filter is invalid")
            params["ccy"] = normalized_ccy
        if begin is not None:
            if not str(begin).isdigit():
                raise ValueError("account bills begin must be a millisecond timestamp")
            params["begin"] = str(begin)
        if end is not None:
            if not str(end).isdigit():
                raise ValueError("account bills end must be a millisecond timestamp")
            params["end"] = str(end)
        if begin is not None and end is not None and int(begin) > int(end):
            raise ValueError("account bills begin must not exceed end")
        if inst_type:
            normalized_type = str(inst_type).strip().upper()
            if normalized_type not in {"SPOT", "MARGIN", "SWAP", "FUTURES", "OPTION", "EVENTS"}:
                raise ValueError("account bills instrument type is invalid")
            params["instType"] = normalized_type
        if bill_type:
            normalized_bill_type = str(bill_type).strip()
            if not normalized_bill_type.isdigit():
                raise ValueError("account bills type must be numeric")
            params["type"] = normalized_bill_type
        return self._request(
            "GET", "/api/v5/account/bills-archive", params=params, private=True,
        )

    def get_account_bills_recent_page(
        self, *, after: str | None = None, limit: int = 100,
        ccy: str | None = None,
    ) -> dict:
        """Fetch one page of account bills from OKX's last-7-days endpoint."""
        if not 1 <= int(limit) <= 100:
            raise ValueError("recent account bills limit must be between 1 and 100")
        params = {"limit": str(int(limit))}
        if after:
            params["after"] = after
        if ccy:
            params["ccy"] = str(ccy).strip().upper()
        return self._request(
            "GET", "/api/v5/account/bills", params=params, private=True,
        )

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
        after: str | None = None, begin: str | None = None, end: str | None = None,
        limit: int = 100,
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
        if end:
            params["end"] = end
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

