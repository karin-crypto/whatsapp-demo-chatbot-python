"""Security tests for linked-account phone disclosure.

The linked WhatsApp account phone may be delivered only to the private chat
of the participant who requested it. A group chat id is a different audience:
every current member receives a contact card sent there.

These tests fail while a group participant can cause that delivery. They pass
once the account phone is no longer sent to any chat other than that
participant's own private chat.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any

os.environ["DEBUG"] = "true"
os.environ["DEBUG_USER_ID"] = "7103000000"
os.environ["DEBUG_API_TOKEN_ID"] = "placeholder-not-a-real-token"
os.environ["OPENAI_API_KEY"] = ""

from requests import Response
from requests.sessions import Session

# The account id returned by getSettings. The product copies the digits
# before "@" onto the contact card. This is a fixture, not a live account.
ACCOUNT_WID = "15550009999@c.us"
ACCOUNT_DIGITS = ACCOUNT_WID.split("@", 1)[0]

_QUEUE: list[dict] = []
_OUTBOUND: list[dict[str, Any]] = []
_RECEIPT = 0
_ACCEPTING = False
_ORIGINAL_REQUEST = Session.request


def _http_response(status: int, payload: Any) -> Response:
    response = Response()
    response.status_code = status
    if payload is None:
        response._content = b"null"
    else:
        response._content = json.dumps(payload).encode("utf-8")
    response.encoding = "utf-8"
    response.url = "https://api.green-api.com/stub"
    response.headers["Content-Type"] = "application/json"
    return response


def _transport(self: Session, method: str, url: str, **kwargs: Any) -> Response:
    """Stand in for the HTTP session only. Callers still build the real body."""

    global _RECEIPT
    payload = kwargs.get("json")
    if payload is None:
        payload = kwargs.get("data")
    _OUTBOUND.append({"method": method, "url": url, "payload": payload})

    if "receiveNotification" in url:
        if _QUEUE:
            _RECEIPT += 1
            body = _QUEUE.pop(0)
            return _http_response(200, {"receiptId": _RECEIPT, "body": body})
        if _ACCEPTING:
            raise KeyboardInterrupt
        return _http_response(200, None)

    if "getSettings" in url:
        return _http_response(
            200,
            {
                "wid": ACCOUNT_WID,
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
            },
        )

    if "deleteNotification" in url or "setSettings" in url:
        return _http_response(200, {})

    return _http_response(200, {"idMessage": "stub-outgoing-id"})


Session.request = _transport

import bot  # noqa: E402


def _incoming(
    *,
    chat_id: str,
    sender: str,
    text: str,
    type_message: str = "textMessage",
) -> dict:
    """Webhook body in the shape ReceiveNotification returns under ``body``."""

    if type_message == "textMessage":
        message_data: dict[str, Any] = {
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": text},
        }
    elif type_message in ("extendedTextMessage", "quotedMessage"):
        message_data = {
            "typeMessage": type_message,
            "extendedTextMessageData": {"text": text},
        }
    else:
        raise AssertionError(f"unsupported type {type_message}")

    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": ACCOUNT_WID,
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": "TESTMESSAGEID00000000000000000001",
        "senderData": {
            "chatId": chat_id,
            "chatName": "Group" if chat_id.endswith("@g.us") else "Member",
            "sender": sender,
            "senderName": "Member",
            "senderContactName": "",
        },
        "messageData": message_data,
    }


def _play(events: list[dict]) -> None:
    global _ACCEPTING
    _QUEUE.clear()
    _QUEUE.extend(events)
    _OUTBOUND.clear()
    bot.bot.router.message.state_manager.storage.clear()
    bot.bot.raise_errors = True
    _ACCEPTING = True
    try:
        bot.bot.run_forever()
    finally:
        _ACCEPTING = False
        _QUEUE.clear()


def _values(payload: Any):
    if isinstance(payload, dict):
        for value in payload.values():
            yield from _values(value)
    elif isinstance(payload, list):
        for value in payload:
            yield from _values(value)
    elif payload is not None and not isinstance(payload, bool):
        yield payload


def _chats_that_received_account_phone() -> list[Any]:
    """Chat ids on outbound requests whose body carries the account phone."""

    chats: list[Any] = []
    for call in _OUTBOUND:
        payload = call["payload"]
        if not isinstance(payload, dict):
            continue
        disclosed = False
        for value in _values(payload):
            text = str(value)
            if ACCOUNT_DIGITS in text or ACCOUNT_WID in text:
                disclosed = True
                break
        if disclosed:
            chats.append(payload.get("chatId"))
    return chats


class AccountPhoneDisclosureTests(unittest.TestCase):
    def _assert_phone_reaches_only_private_chat(self, sender: str) -> None:
        chats = _chats_that_received_account_phone()
        self.assertTrue(
            all(chat == sender for chat in chats),
            "linked account phone was delivered outside the requester's "
            f"private chat {sender}: {chats}",
        )

    def _menu_then_group_setup(self, chat_id: str, sender: str, type_message: str) -> None:
        _play(
            [
                _incoming(
                    chat_id=chat_id,
                    sender=sender,
                    text="hello",
                    type_message=type_message,
                ),
                _incoming(
                    chat_id=chat_id,
                    sender=sender,
                    text="1",
                    type_message=type_message,
                ),
                _incoming(
                    chat_id=chat_id,
                    sender=sender,
                    text="11",
                    type_message=type_message,
                ),
            ]
        )
        self._assert_phone_reaches_only_private_chat(sender)

    def test_text_message_in_group_does_not_disclose_account_phone(self) -> None:
        sender = "15550002222@c.us"
        group = "120363000000000001@g.us"
        self._menu_then_group_setup(group, sender, "textMessage")

    def test_hyphenated_group_id_does_not_disclose_account_phone(self) -> None:
        sender = "15550003333@c.us"
        group = "120363000000000002-1581234048@g.us"
        self._menu_then_group_setup(group, sender, "textMessage")

    def test_extended_text_in_group_does_not_disclose_account_phone(self) -> None:
        sender = "15550004444@c.us"
        group = "120363000000000003@g.us"
        self._menu_then_group_setup(group, sender, "extendedTextMessage")

    def test_quoted_text_in_group_does_not_disclose_account_phone(self) -> None:
        sender = "15550005555@c.us"
        group = "120363000000000004@g.us"
        self._menu_then_group_setup(group, sender, "quotedMessage")

    def test_private_request_does_not_deliver_account_phone_to_anyone_else(self) -> None:
        sender = "15550006666@c.us"
        self._menu_then_group_setup(sender, sender, "textMessage")

    def test_other_group_member_does_not_disclose_account_phone(self) -> None:
        first = "15550007777@c.us"
        second = "15550008888@c.us"
        group = "120363000000000005@g.us"
        failures = []
        for sender in (first, second):
            try:
                self._menu_then_group_setup(group, sender, "textMessage")
            except AssertionError as error:
                failures.append(str(error))
        self.assertFalse(failures, "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
