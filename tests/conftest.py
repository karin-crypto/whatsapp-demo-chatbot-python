"""Load the demo bot without contacting Green API or OpenAI.

The HTTP client is replaced before ``bot`` is imported. ``bot.py`` builds
two Green API clients at import time (``WhatsappGptBot`` and ``GreenAPIBot``),
and each one calls account settings and drains the notification queue.
"""

from __future__ import annotations

import json
import os

os.environ["DEBUG"] = "true"
os.environ["DEBUG_USER_ID"] = "7103000000"
os.environ["DEBUG_API_TOKEN_ID"] = "placeholder-api-token"
os.environ["OPENAI_API_KEY"] = "placeholder-openai-key"

from requests import Response as RequestsResponse
from requests import Session

# Recorded request bodies for methods that publish a WhatsApp message.
outbound_requests: list[dict] = []


def _http_response(status_code: int, body: str) -> RequestsResponse:
    response = RequestsResponse()
    response.status_code = status_code
    response.headers["Content-Type"] = "application/json"
    response.encoding = "utf-8"
    response._content = body.encode()
    return response


def _stub_session_request(self: Session, method: str, url: str, **kwargs):
    payload = kwargs.get("json")
    if not isinstance(payload, dict):
        payload = {}

    if "receiveNotification" in url:
        # Empty queue. whatsapp_api_client_python.response.Response treats
        # a 200 body of ``null`` as data None, which stops the startup drain.
        return _http_response(200, "null")

    if "getSettings" in url:
        return _http_response(
            200,
            json.dumps(
                {
                    "incomingWebhook": "yes",
                    "outgoingMessageWebhook": "yes",
                    "outgoingAPIMessageWebhook": "yes",
                    "wid": "79000000000@c.us",
                }
            ),
        )

    if method.upper() == "POST" and (
        "/sendMessage/" in url
        or "/sendFileByUrl/" in url
        or "/sendFileByUpload/" in url
        or "/sendButtons/" in url
        or "/sendInteractiveButtons" in url
        or "/sendPoll/" in url
    ):
        outbound_requests.append(
            {
                "method": method,
                "endpoint": url.rsplit("/", 2)[-2],
                "body": payload,
            }
        )
        return _http_response(200, json.dumps({"idMessage": "outbound-placeholder"}))

    return _http_response(200, json.dumps({"ok": True}))


Session.request = _stub_session_request  # type: ignore[method-assign]

import logging

import bot as demo_bot  # noqa: E402

logging.getLogger().setLevel(logging.WARNING)
logging.getLogger("whatsapp_demo_bot").setLevel(logging.WARNING)

MODEL_REPLY = "MODEL-REPLY-SENTINEL"

completion_calls: list[dict] = []


class _CompletionMessage:
    def __init__(self, content: str):
        self.content = content


class _CompletionChoice:
    def __init__(self, content: str):
        self.message = _CompletionMessage(content)


class _Completion:
    def __init__(self, content: str):
        self.choices = [_CompletionChoice(content)]


def _fake_completion_create(**kwargs):
    completion_calls.append(kwargs)
    return _Completion(MODEL_REPLY)


demo_bot.gpt_bot.openai_client.chat.completions.create = _fake_completion_create


def reset_bot_state() -> None:
    demo_bot.bot.router.message.state_manager.storage.clear()
    demo_bot.gpt_bot.sessions.clear()
    outbound_requests.clear()
    completion_calls.clear()

