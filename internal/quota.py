from __future__ import annotations

import threading
import time
from contextvars import ContextVar
from functools import wraps
from logging import Logger
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional

if TYPE_CHECKING:
    from whatsapp_api_client_python.API import GreenApi
    from whatsapp_chatbot_python import GreenAPIBot

GROUP_CHAT_SUFFIX = "@g.us"

# Every GREEN-API entry point that performs an HTTP call.
_GATED_API_METHODS = ("request", "requestAsync", "raw_request", "raw_request_async")

# Sender whose inbound event is being handled; None outside of dispatch
# (startup settings, notification polling), which is not charged.
_current_sender: ContextVar[Optional[str]] = ContextVar(
    "outbound_quota_sender", default=None
)


class OutboundQuotaExceeded(Exception):
    pass


class OutboundQuota:
    """
    Fixed-window budget of provider calls, per sender and for all senders.
    """

    def __init__(
        self, per_sender_limit: int, global_limit: int, window_seconds: float
    ) -> None:
        self.per_sender_limit = per_sender_limit
        self.global_limit = global_limit
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._senders: Dict[str, List[float]] = {}
        self._global: List[float] = [time.time(), 0]

    def _expired(self, window: List[float], now: float) -> bool:
        return now - window[0] >= self.window_seconds

    def _sender_window(self, sender: str, now: float) -> List[float]:
        window = self._senders.get(sender)
        if window is None or self._expired(window, now):
            window = [now, 0]
            self._senders[sender] = window
        return window

    def _global_window(self, now: float) -> List[float]:
        if self._expired(self._global, now):
            self._global = [now, 0]
            self._senders = {
                sender: window
                for sender, window in self._senders.items()
                if not self._expired(window, now)
            }
        return self._global

    def has_budget(self, sender: str) -> bool:
        now = time.time()
        with self._lock:
            return (
                self._global_window(now)[1] < self.global_limit
                and self._sender_window(sender, now)[1] < self.per_sender_limit
            )

    def try_consume(self, sender: str) -> bool:
        now = time.time()
        with self._lock:
            global_window = self._global_window(now)
            sender_window = self._sender_window(sender, now)
            if (
                global_window[1] >= self.global_limit
                or sender_window[1] >= self.per_sender_limit
            ):
                return False
            global_window[1] += 1
            sender_window[1] += 1
            return True


def _gate_api_method(func: Callable[..., Any], quota: OutboundQuota) -> Callable[..., Any]:
    @wraps(func)
    def gated(*args: Any, **kwargs: Any) -> Any:
        sender = _current_sender.get()
        if sender is not None and not quota.try_consume(sender):
            raise OutboundQuotaExceeded(sender)
        return func(*args, **kwargs)

    return gated


def install_outbound_quota(
    bot: GreenAPIBot,
    quota: OutboundQuota,
    logger: Logger,
    extra_apis: Iterable[GreenApi] = (),
) -> None:
    """
    Charge every provider call made while handling an inbound event to the
    event's sender, refuse calls past the budget, and drop group chat events.
    """

    for api in (bot.api, *extra_apis):
        for name in _GATED_API_METHODS:
            original = getattr(api, name, None)
            if original is not None:
                setattr(api, name, _gate_api_method(original, quota))

    route_event = bot.router.route_event

    def gated_route_event(event: dict) -> None:
        sender_data = event.get("senderData") or {}
        chat_id = sender_data.get("chatId") or ""
        sender = sender_data.get("sender") or chat_id

        if chat_id.lower().endswith(GROUP_CHAT_SUFFIX):
            logger.debug(f"Ignoring event from group chat {chat_id}")
            return

        if not quota.has_budget(sender):
            logger.warning(f"Outbound quota exhausted, ignoring event from {sender}")
            return

        token = _current_sender.set(sender)
        try:
            route_event(event)
        except OutboundQuotaExceeded:
            logger.warning(f"Outbound quota reached while handling event from {sender}")
        finally:
            _current_sender.reset(token)

    bot.router.route_event = gated_route_event
