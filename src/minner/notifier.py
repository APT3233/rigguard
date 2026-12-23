"""Optional Telegram Bot alert notifier with per-event rate limiting."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import time
import urllib.request


LOGGER = logging.getLogger("minner.notifier")


def _default_transport(url: str, payload: bytes) -> None:
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        resp.read()


class TelegramNotifier:
    """Best-effort Telegram alert sender; silent no-op when unconfigured."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        cooldown_seconds: int = 300,
        transport: Callable[[str, bytes], None] | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._cooldown_seconds = max(0, int(cooldown_seconds))
        self._transport = transport or _default_transport
        self._last_sent: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._bot_token and self._chat_id)

    def reconfigure(self, bot_token: str, chat_id: str, cooldown_seconds: int) -> None:
        """Reload Telegram credentials and cooldown live while preserving rate-limit history."""
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._cooldown_seconds = max(0, int(cooldown_seconds))

    def send(
        self,
        event_key: str,
        text: str,
        now_ts: float | None = None,
        parse_mode: str | None = "HTML",
        reply_markup: dict[str, object] | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        now = time.time() if now_ts is None else now_ts
        last = self._last_sent.get(event_key)
        if last is not None and (now - last) < self._cooldown_seconds:
            return False

        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        body: dict[str, object] = {"chat_id": self._chat_id, "text": text}
        if parse_mode:
            body["parse_mode"] = parse_mode
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        payload = json.dumps(body).encode("utf-8")
        try:
            self._transport(url, payload)
        except Exception as exc:  # noqa: BLE001 — alerts must never crash watchdog
            LOGGER.warning("Telegram alert delivery failed (%s): %s", event_key, exc)
            return False

        self._last_sent[event_key] = now
        return True
