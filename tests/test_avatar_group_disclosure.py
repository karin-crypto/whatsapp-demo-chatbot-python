"""Avatar menu replies must stay in the sender's private chat.

The menu selection "9" is handled by main_menu_option_9_handler. That
handler loads the sender profile photo and passes the returned URL to
the provider send-file method. These tests drive the same incoming
notification path the running bot uses and fail while that file is
addressed to any chat other than the sender's own private chat.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

# Importing the bot constructs its clients at module import. Point those
# clients at placeholders and stop the HTTP session before that import so
# the test never uses a real credential or opens a real connection.
os.environ["DEBUG"] = "true"
os.environ["DEBUG_USER_ID"] = "placeholder-user"
os.environ["DEBUG_API_TOKEN_ID"] = "placeholder-token"
os.environ["OPENAI_API_KEY"] = "placeholder-openai-key"
os.chdir(Path(__file__).resolve().parents[1])

import requests

# Documented GetAvatar response link, made unique per requested chat so a
# later send can be tied to that response. See GetAvatar response parameters.
AVATAR_URL_PREFIX = "https://pps.whatsapp.net/v/link/to/the/image-"

RECORDED_CALLS: list[dict] = []
PENDING_NOTIFICATIONS: list[dict] = []
_RECEIPT_ID = 1


def _avatar_url(chat_id: str) -> str:
    digits = str(chat_id).split("@", 1)[0]
    return f"{AVATAR_URL_PREFIX}{digits}"


def _response(status_code: int, payload) -> requests.Response:
    raw = json.dumps(payload).encode("utf-8")
    response = requests.Response()
    response.status_code = status_code
    response._content = raw
    response.encoding = "utf-8"
    response.url = "https://api.green-api.com/stub"
    response.headers["Content-Type"] = "application/json"
    return response


def _transport(self, method, url, *args, **kwargs):
    """Stand in for the HTTP transport only.

    Request bodies are still built by whatsapp-api-client-python 0.0.53
    (Sending.sendFileByUrl and ServiceMethods.getAvatar). This function
    records that body and returns the documented JSON shape.
    """

    payload = kwargs.get("json")
    if isinstance(payload, dict):
        payload = json.loads(json.dumps(payload))
    RECORDED_CALLS.append(
        {"method": method, "url": url, "payload": payload}
    )

    if "getSettings/" in url:
        # The chatbot enables incoming messages on startup. getSettings is
        # read by GreenAPIBot._update_settings before the receive loop.
        return _response(
            200,
            {
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
            },
        )

    if "receiveNotification/" in url:
        if PENDING_NOTIFICATIONS:
            return _response(200, PENDING_NOTIFICATIONS.pop(0))
        return _response(200, None)

    if "getAvatar/" in url:
        requested = ""
        if isinstance(payload, dict):
            requested = str(payload.get("chatId", ""))
        # Fields from the GetAvatar response: urlAvatar, available, base64Avatar.
        # A non-empty urlAvatar with available true is the case the handler sends.
        return _response(
            200,
            {
                "urlAvatar": _avatar_url(requested),
                "available": True,
                "base64Avatar": "cGxhY2Vob2xkZXI=",
            },
        )

    if "sendFileByUrl/" in url or "sendMessage/" in url:
        return _response(200, {"idMessage": "stub-outgoing-id"})

    return _response(200, {})


requests.Session.request = _transport

import bot  # noqa: E402


class SwitchingSenderData(dict):
    """senderData whose chatId changes after the first lookup.

    The handler reads senderData.chatId once per property access. A check
    that looks the id up, then looks it up again for the send, must not
    send the photo to the later id.
    """

    def __init__(self, sender_data, private_chat, group_chat, private_reads):
        super().__init__(sender_data)
        self.private_chat = private_chat
        self.group_chat = group_chat
        self.private_reads = private_reads
        self.reads = 0
        self["chatId"] = private_chat

    def __getitem__(self, key):
        if key == "chatId":
            self.reads += 1
            if self.reads <= self.private_reads:
                return self.private_chat
            return self.group_chat
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        if key == "chatId":
            return self[key]
        return dict.get(self, key, default)


def _next_receipt() -> int:
    global _RECEIPT_ID
    receipt = _RECEIPT_ID
    _RECEIPT_ID += 1
    return receipt


def _incoming_body(sender, chat_id, message_data, sender_name="Alex"):
    """Incoming message body in the provider's documented shape.

    Personal chats use the same id for chatId and sender. Group chats use
    a chatId ending in @g.us and a sender ending in @c.us.
    """

    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": "79876543210@c.us",
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": f"INCOMING{_next_receipt()}",
        "senderData": {
            "chatId": chat_id,
            "chatName": "Group" if chat_id != sender else sender_name,
            "sender": sender,
            "senderName": sender_name,
            "senderContactName": sender_name,
        },
        "messageData": message_data,
    }


def _text_message(text):
    return {
        "typeMessage": "textMessage",
        "textMessageData": {"textMessage": text},
    }


def _extended_text_message(text):
    return {
        "typeMessage": "extendedTextMessage",
        "extendedTextMessageData": {
            "text": text,
            "description": "",
            "title": "",
            "forwardingScore": 0,
            "isForwarded": False,
        },
    }


def _quoted_message(text):
    return {
        "typeMessage": "quotedMessage",
        "extendedTextMessageData": {
            "text": text,
            "stanzaId": "46618B98B3B9DF50F123456789123456",
            "participant": "79001230000@c.us",
            "forwardingScore": 0,
            "isForwarded": False,
        },
        "quotedMessage": {
            "stanzaId": "46618B98B3B9DF50F123456789123456",
            "participant": "79061230000@c.us",
            "typeMessage": "textMessage",
        },
    }


def dispatch_incoming(body: dict) -> None:
    """Feed one notification the way Bot.run_forever does.

    receiveNotification returns {receiptId, body}. run_forever passes
    that body to Router.route_event. The HTTP response is parsed by
    whatsapp_api_client_python.response.Response.
    """

    PENDING_NOTIFICATIONS.append(
        {"receiptId": _next_receipt(), "body": body}
    )
    response = bot.bot.api.receiving.receiveNotification()
    if not response.data or "body" not in response.data:
        raise AssertionError("incoming notification was not returned")
    bot.bot.router.route_event(response.data["body"])


def _open_menu(sender: str, chat_id: str) -> None:
    """Walk the real handlers from no state, through language, to MENU.

    State is stored for the sender, which is what a later menu selection
    in another chat looks up.
    """

    dispatch_incoming(_incoming_body(sender, chat_id, _text_message("hello")))
    dispatch_incoming(_incoming_body(sender, chat_id, _text_message("1")))


def _avatar_destinations(sender: str) -> list:
    marker = _avatar_url(sender)
    destinations = []
    for call in RECORDED_CALLS:
        payload = call["payload"]
        if not isinstance(payload, dict):
            continue
        if marker not in json.dumps(payload):
            continue
        destinations.append(
            {
                "url": call["url"],
                "chatId": payload.get("chatId"),
            }
        )
    return destinations


def _assert_avatar_only_in_private_chat(testcase, sender: str) -> None:
    leaked = [
        item
        for item in _avatar_destinations(sender)
        if item["chatId"] != sender
    ]
    if leaked:
        shown = [
            {"chatId": item["chatId"], "endpoint": item["url"].rsplit("/", 2)[-2]}
            for item in leaked
        ]
        testcase.fail(
            "profile photo was sent outside the sender's private chat: "
            f"{shown}"
        )


class AvatarPrivateChatTests(unittest.TestCase):
    def setUp(self):
        RECORDED_CALLS.clear()
        PENDING_NOTIFICATIONS.clear()

    def test_private_text_chat_receives_sender_avatar(self):
        sender = "79001234571@c.us"
        _open_menu(sender, sender)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, sender, _text_message("9"))
        )

        destinations = _avatar_destinations(sender)
        self.assertTrue(
            destinations,
            "the sender's private chat should still receive the avatar file",
        )
        _assert_avatar_only_in_private_chat(self, sender)
        self.assertTrue(
            any("sendFileByUrl/" in item["url"] for item in destinations),
            "the avatar should be sent with the provider send-file method",
        )

    def test_private_lid_chat_receives_sender_avatar(self):
        sender = "120650379300963@lid"
        _open_menu(sender, sender)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, sender, _text_message("9"))
        )

        destinations = _avatar_destinations(sender)
        self.assertTrue(
            destinations,
            "a private chat whose id matches the sender should receive the avatar",
        )
        _assert_avatar_only_in_private_chat(self, sender)

    def test_group_text_menu_selection_does_not_publish_avatar(self):
        sender = "79001234567@c.us"
        group = "120363369140947676@g.us"
        _open_menu(sender, group)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, group, _text_message("9"))
        )

        _assert_avatar_only_in_private_chat(self, sender)

    def test_hyphenated_group_id_does_not_publish_avatar(self):
        sender = "79001234572@c.us"
        group = "79876543210-1581234048@g.us"
        _open_menu(sender, group)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, group, _text_message("9"))
        )

        _assert_avatar_only_in_private_chat(self, sender)

    def test_group_extended_text_menu_selection_does_not_publish_avatar(self):
        sender = "79001234573@c.us"
        group = "120363043968066561@g.us"
        _open_menu(sender, sender)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, group, _extended_text_message("9"))
        )

        _assert_avatar_only_in_private_chat(self, sender)

    def test_group_quoted_menu_selection_does_not_publish_avatar(self):
        sender = "79001234574@c.us"
        group = "120363369140947676@g.us"
        _open_menu(sender, sender)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, group, _quoted_message("9"))
        )

        _assert_avatar_only_in_private_chat(self, sender)

    def test_other_personal_chat_does_not_receive_sender_avatar(self):
        sender = "79001234575@c.us"
        other_chat = "79009998877@c.us"
        _open_menu(sender, sender)
        RECORDED_CALLS.clear()

        dispatch_incoming(
            _incoming_body(sender, other_chat, _text_message("9"))
        )

        _assert_avatar_only_in_private_chat(self, sender)

    def test_reread_chat_id_cannot_redirect_avatar_to_group(self):
        sender = "79001234576@c.us"
        group = "120363369140947676@g.us"
        _open_menu(sender, sender)
        RECORDED_CALLS.clear()

        body = _incoming_body(sender, sender, _text_message("9"))
        body["senderData"] = SwitchingSenderData(
            body["senderData"],
            private_chat=sender,
            group_chat=group,
            private_reads=1,
        )
        # The switching id cannot survive a JSON queue item. Deliver the
        # event object the router already passes to handlers.
        bot.bot.router.route_event(body)

        _assert_avatar_only_in_private_chat(self, sender)


if __name__ == "__main__":
    unittest.main()
