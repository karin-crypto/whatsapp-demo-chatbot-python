from __future__ import annotations

import logging
from collections import deque
from threading import Lock
from time import monotonic
from typing import Any, Deque, Dict, Optional, Set

import httpx
from whatsapp_chatbot_python import Notification
from whatsapp_chatgpt_python import WhatsappGptBot
from whatsapp_chatgpt_python.utils import Utils

MAX_PROMPTS_PER_SENDER = 3
QUOTA_WINDOW_SECONDS = 24 * 60 * 60
MAX_PROMPT_CHARACTERS = 1000
# Media handlers wrap captions, transcriptions, contacts, polls etc. in extra text
MAX_INPUT_CHARACTERS = MAX_PROMPT_CHARACTERS + 500
MAX_COMPLETION_TOKENS = 512
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
INLINE_WAIT_SECONDS = 1.0
WORKER_THREADS = 4

BUSY_ANSWER_KEY = "chat_gpt_busy"
QUOTA_EXCEEDED_ANSWER_KEY = "chat_gpt_quota_exceeded"
PROMPT_TOO_LONG_ANSWER_KEY = "chat_gpt_prompt_too_long"

logger = logging.getLogger("whatsapp_demo_bot")


class SenderQuota:
    """
    Per-sender ChatGPT quota, kept apart from the chat state so that
    a state reset (e.g. after inactivity) does not restore the quota.
    """

    def __init__(self, max_prompts: int, window_seconds: float):
        self.max_prompts = max_prompts
        self.window_seconds = window_seconds
        self._lock = Lock()
        self._usage: Dict[str, Deque[float]] = {}
        self._in_flight: Set[str] = set()

    def acquire(self, sender: str) -> Optional[str]:
        """
        Reserves one prompt for `sender` and marks a call as in flight.
        Returns `None` on success, otherwise the answer key for the rejection.
        """

        now = monotonic()
        with self._lock:
            if sender in self._in_flight:
                return BUSY_ANSWER_KEY

            usage = self._usage.setdefault(sender, deque())
            while usage and now - usage[0] >= self.window_seconds:
                usage.popleft()

            if len(usage) >= self.max_prompts:
                return QUOTA_EXCEEDED_ANSWER_KEY

            usage.append(now)
            self._in_flight.add(sender)
            return None

    def release(self, sender: str) -> None:
        with self._lock:
            self._in_flight.discard(sender)


def get_prompt_text(notification: Notification) -> str:
    """
    Returns the text typed by the sender: the message text or a media caption
    """

    text = notification.message_text
    if text is not None:
        return text

    message_data = notification.get_message_data() or {}
    file_data = message_data.get("fileMessageData") or {}
    return file_data.get("caption") or ""


def get_content_length(content: Any) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(item["text"])
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return 0


class BoundedWhatsappGptBot(WhatsappGptBot):
    """
    WhatsappGptBot whose OpenAI calls have a deadline, no retries,
    a completion token cap and an input size cap.
    """

    def __init__(
        self,
        *args: Any,
        max_completion_tokens: int,
        max_input_characters: int,
        request_timeout: httpx.Timeout,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)

        self.max_completion_tokens = max_completion_tokens
        self.max_input_characters = max_input_characters

        self.openai_client = self.openai_client.with_options(
            timeout=request_timeout, max_retries=0
        )
        self.message_handlers.openai_client = self.openai_client

        # The library hooks `process_with_gpt` into every Notification and
        # forwards unhandled messages to the model, bypassing per-sender quotas.
        self._cleanup_router()

    def process_chat_sync(
        self, notification: Notification, oversized_answer: Optional[str] = None
    ) -> None:
        chat_id = notification.chat

        try:
            message_content = self.message_handlers.process_message_sync(notification)

            if message_content is None:
                logger.warning("No message content to process")
                return

            if not isinstance(message_content, (str, list)):
                logger.warning(f"Unsupported message content type: {type(message_content)}")
                notification.answer(self.error_message)
                return

            if get_content_length(message_content) > self.max_input_characters:
                notification.answer(oversized_answer or self.error_message)
                return

            session_data = self.get_session_data(chat_id)
            messages = Utils.trim_conversation_history(
                session_data.messages + [{"role": "user", "content": message_content}],
                self.max_history_length,
                preserve_system=True,
            )

            response = self.openai_client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_completion_tokens=self.max_completion_tokens,
            )
            response_text = response.choices[0].message.content

            session_data.messages = messages + [
                {"role": "assistant", "content": response_text}
            ]
            self.update_session_data(chat_id, session_data)

            notification.answer(response_text)

        except Exception as e:
            logger.exception(f"Error processing ChatGPT message: {e}")
            notification.answer(self.error_message)
