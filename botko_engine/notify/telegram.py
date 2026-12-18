"""Telegram notifications: fire-and-forget, never blocks or breaks trading.

Messages go through a small queue drained by one background thread. The bot
token is never logged: errors are reported by type and HTTP status only.
"""
from __future__ import annotations

import os
import queue
import threading
import time
from typing import Any, Callable

API = "https://api.telegram.org/bot{token}/sendMessage"
MAX_QUEUE = 50
MIN_INTERVAL_S = 1.1        # Telegram: about 1 message per second to one chat


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, *, post: Callable[..., Any] | None = None,
                 sleep: Callable[[float], None] = time.sleep, start_thread: bool = True):
        self._token = str(token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self._post = post
        self._sleep = sleep
        self._queue: queue.Queue[str] = queue.Queue(maxsize=MAX_QUEUE)
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.last_error = ""
        self.last_sent_ms = 0
        if self.configured and start_thread:
            threading.Thread(target=self._worker, name="botko-telegram", daemon=True).start()

    @classmethod
    def from_env(cls, env=os.environ, **kwargs) -> "TelegramNotifier":
        return cls(env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", ""), **kwargs)

    @property
    def configured(self) -> bool:
        return bool(self._token and self.chat_id)

    def status(self) -> dict[str, Any]:
        return {"configured": self.configured, "sent": self.sent, "failed": self.failed,
                "dropped": self.dropped, "last_error": self.last_error, "last_sent_ms": self.last_sent_ms}

    def notify(self, text: str) -> bool:
        """Queue a message; returns False when not configured or the queue is full."""
        if not self.configured or not text:
            return False
        try:
            self._queue.put_nowait(str(text)[:3900])
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def send_now(self, text: str) -> None:
        """Send synchronously (dashboard test button). Raises RuntimeError with a safe message."""
        if not self.configured:
            raise RuntimeError("Telegram nie je nastavený (TELEGRAM_BOT_TOKEN a TELEGRAM_CHAT_ID na Renderi).")
        self._send(str(text)[:3900])

    def _send(self, text: str) -> None:
        post = self._post
        if post is None:
            import requests
            post = requests.post
        try:
            response = post(API.format(token=self._token),
                            json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
                            timeout=10)
        except Exception as exc:   # the exception text may contain the URL (token): never keep it
            self.failed += 1
            self.last_error = f"spojenie zlyhalo ({type(exc).__name__})"
            raise RuntimeError(f"Telegram: {self.last_error}") from None
        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            detail = ""
            try:
                detail = str((response.json() or {}).get("description") or "")[:120]
            except Exception:
                pass
            self.failed += 1
            self.last_error = f"HTTP {status} {detail}".strip()
            raise RuntimeError(f"Telegram odmietol správu: {self.last_error}")
        self.sent += 1
        self.last_error = ""
        self.last_sent_ms = int(time.time() * 1000)

    def _worker(self) -> None:
        while True:
            text = self._queue.get()
            try:
                self._send(text)
            except RuntimeError as exc:
                print(f"[TELEGRAM] {exc}")
            self._sleep(MIN_INTERVAL_S)


def fmt_num(value, digits: int = 8) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{number:.{digits}f}".rstrip("0").rstrip(".")
    return text or "0"
