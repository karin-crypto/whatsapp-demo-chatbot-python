"""Local stand-in for the GREEN-API HTTP session used by the demo bot.

whatsapp-api-client-python 0.0.53 sends every account, group, and message
call through ``requests.Session.request`` (``GreenApi.request``). Replacing
that one method keeps ``Groups.createGroup``, ``Account.getSettings``,
``Sending.sendMessage``, and ``Sending.sendFileByUrl`` on the real library
path. Nothing is sent to the provider.
"""

from __future__ import annotations

import json
import os
from typing import Any

os.environ["DEBUG"] = "true"
os.environ["DEBUG_USER_ID"] = "debug-instance"
os.environ["DEBUG_API_TOKEN_ID"] = "debug-token-placeholder"
os.environ.setdefault("OPENAI_API_KEY", "")

import requests
from requests import Response as RequestsResponse

BOT_WID = "71000000000@c.us"

# Documented CreateGroup / SetGroupPicture response fields:
# https://green-api.com/en/docs/api/groups/CreateGroup/
# https://green-api.com/en/docs/api/groups/SetGroupPicture/
_KNOWN_ENDPOINTS = {
    "createGroup",
    "setGroupPicture",
    "getSettings",
    "setSettings",
    "sendMessage",
    "sendContact",
    "sendFileByUrl",
    "receiveNotification",
    "deleteNotification",
    "getStateInstance",
    "getStatusInstance",
}


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._groups = 0

    def clear(self) -> None:
        self.calls.clear()
        self._groups = 0

    def add(self, call: dict[str, Any]) -> None:
        self.calls.append(call)

    def next_group(self) -> dict[str, Any]:
        self._groups += 1
        number = self._groups
        return {
            "created": True,
            "chatId": f"12036300000000000{number}@g.us",
            "groupInviteLink": f"https://chat.whatsapp.com/invite-placeholder-{number}",
        }


recorder = Recorder()


def endpoint_of(url: str) -> str:
    parts = [part for part in url.split("?")[0].rstrip("/").split("/") if part]
    for part in parts:
        if part in _KNOWN_ENDPOINTS:
            return part
    return parts[-1] if parts else ""


def _response(payload: Any) -> RequestsResponse:
    text = "null" if payload is None else json.dumps(payload)
    response = RequestsResponse()
    response.status_code = 200
    response._content = text.encode("utf-8")
    response.encoding = "utf-8"
    response.url = "https://api.green-api.com/"
    response.headers["Content-Type"] = "application/json"
    return response


def _close_files(files: Any) -> None:
    if not files:
        return
    for item in files.values():
        handle = item[1] if isinstance(item, tuple) and len(item) > 1 else item
        close = getattr(handle, "close", None)
        if close:
            close()


def stand_in_request(self, method: str, url: str, **kwargs: Any) -> RequestsResponse:
    endpoint = endpoint_of(url)
    body = kwargs.get("json")
    if body is None:
        body = kwargs.get("data")
    _close_files(kwargs.get("files"))
    recorder.add(
        {
            "method": method.upper(),
            "endpoint": endpoint,
            "body": body if isinstance(body, dict) else {},
        }
    )

    if endpoint == "receiveNotification":
        return _response(None)
    if endpoint == "getSettings":
        return _response(
            {
                "wid": BOT_WID,
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
            }
        )
    if endpoint == "createGroup":
        return _response(recorder.next_group())
    if endpoint == "setGroupPicture":
        return _response(
            {
                "setGroupPicture": True,
                "urlAvatar": "https://example.invalid/avatar.jpg",
                "reason": "",
            }
        )
    if endpoint == "sendMessage":
        return _response({"idMessage": "outbound-message"})
    if endpoint == "sendContact":
        return _response({"idMessage": "outbound-contact"})
    if endpoint == "sendFileByUrl":
        return _response({"idMessage": "outbound-file"})
    return _response({"ok": True})


requests.Session.request = stand_in_request
