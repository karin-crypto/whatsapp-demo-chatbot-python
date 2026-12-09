"""Outbound send quotas for the demo menu.

These tests drive the real router in bot.py (whatsapp-chatbot-python 0.9.9)
and the real GREEN-API client methods (whatsapp-api-client-python 0.0.53).
HTTP is stopped at requests.Session.request, after the client has built the
request, so no call leaves the process.

They fail while a sender can repeat a menu action and produce another
provider call. They pass when all of the following hold.

Contract
- Count every GREEN-API HTTP call made while handling inbound notifications:
  sendMessage, sendFileByUrl, sendContact, sendLocation, sendPoll,
  sendInteractiveButtons, sendInteractiveButtonsReply, getAvatar,
  getSettings, createGroup, and setGroupPicture.
- A sender may cause at most PER_SENDER_PROVIDER_CALLS of those calls in
  one window. All senders together may cause at most
  GLOBAL_PROVIDER_CALLS in that same window.
- The window is QUOTA_WINDOW_SECONDS long. Read the clock with time.time()
  at the moment of the call. After the window elapses the budgets refill,
  including for a sender who already hit the cap. State reset ("stop") and
  a new menu session must not refill the budget early.
- delaySendMessagesMilliseconds only spaces delivery. It is not a quota.
- Inbound messages whose chat id ends with "@g.us" must not cause any
  further provider call that names that group id once the sender has
  finished onboarding (the language prompt and the one welcome file).
  Repeating a menu option, including 2, 3, 4, 5, 13, 17, and "menu",
  must not post another file, text, contact, location, poll, or button
  message into the group.
- A private chat (chat id == sender id) still receives the sends for one
  menu action. Repeats do not.

The first private action for each option below must still reach the
provider. A fix that drops the menu entirely does not satisfy the tests.

Not covered here
- chat_gpt_handler after option 14 when an OpenAI key is configured.
  That path calls WhatsappGptBot.process_chat_sync. Option 14 with no
  key is covered. No key is placed in this file.

Run from the repository root:

    python3 tests/test_menu_send_quota.py
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.chdir(REPO)

# Placeholders only. The suite never sends them to a network.
os.environ["DEBUG"] = "True"
os.environ["DEBUG_USER_ID"] = "placeholder-instance"
os.environ["DEBUG_API_TOKEN_ID"] = "placeholder-not-a-credential"
os.environ.pop("OPENAI_API_KEY", None)

import requests

PER_SENDER_PROVIDER_CALLS = 9
GLOBAL_PROVIDER_CALLS = 12
QUOTA_WINDOW_SECONDS = 86400
REPEATS = 20
GROUP_CHAT = "120363040000000001@g.us"

# Paths the menu handlers reach through whatsapp-api-client-python 0.0.53.
COUNTED_FRAGMENTS = (
    "/sendMessage/",
    "/sendFileByUrl/",
    "/sendFileByUpload/",
    "/sendContact/",
    "/sendLocation/",
    "/sendPoll/",
    "/sendInteractiveButtons/",
    "/sendInteractiveButtonsReply/",
    "/sendButtons/",
    "/getAvatar/",
    "/getSettings/",
    "/createGroup/",
    "/setGroupPicture/",
)

_RECORDS: list[dict] = []


class _Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


CLOCK = _Clock()


def _install_clock() -> None:
    import time

    time.time = CLOCK.time


def _response(text: str):
    response = requests.Response()
    response.status_code = 200
    response._content = text.encode()
    response.url = "https://api.green-api.com/local"
    return response


def _body_for(url: str) -> str:
    if "receiveNotification" in url or "deleteNotification" in url:
        return "null"
    if "getAvatar" in url:
        return json.dumps(
            {"urlAvatar": "https://example.test/avatar.jpg", "existsWhatsapp": True}
        )
    if "getSettings" in url or "getWaSettings" in url:
        return json.dumps(
            {
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
                "wid": "70000000000@c.us",
            }
        )
    if "createGroup" in url:
        return json.dumps(
            {
                "created": True,
                "chatId": "120363099999999999@g.us",
                "groupInviteLink": "https://example.test/invite",
            }
        )
    if "setGroupPicture" in url:
        return json.dumps({"setGroupPicture": True})
    if "setSettings" in url:
        return json.dumps({"saveSettings": True})
    return json.dumps({"idMessage": "local-id"})


def _blocked_request(self, method, url, **kwargs):
    payload = kwargs.get("json")
    if payload is None:
        payload = kwargs.get("data")
    _RECORDS.append(
        {
            "method": method,
            "url": url,
            "body": payload if isinstance(payload, dict) else {},
        }
    )
    return _response(_body_for(url))


requests.Session.request = _blocked_request
_install_clock()

import bot  # noqa: E402
import logging

# The module object is `bot`; the running GreenAPIBot instance is `bot.bot`.
demo = bot.bot
logging.getLogger("whatsapp_demo_bot").setLevel(logging.ERROR)
logging.getLogger("whatsapp-chatbot-python").setLevel(logging.ERROR)


def _counted(records: list[dict]) -> list[dict]:
    return [
        record
        for record in records
        if any(fragment in record["url"] for fragment in COUNTED_FRAGMENTS)
    ]


def _chat_id(record: dict) -> str | None:
    body = record["body"]
    chat_id = body.get("chatId")
    if isinstance(chat_id, str):
        return chat_id
    return None


class _Ids:
    def __init__(self) -> None:
        self.sender = 0
        self.message = 0

    def next_sender(self) -> str:
        self.sender += 1
        return f"7900{self.sender:08d}@c.us"

    def next_message(self) -> str:
        self.message += 1
        return f"local-message-{self.message}"


IDS = _Ids()


def _deliver(sender: str, chat: str, text: str, kind: str = "text") -> None:
    if kind == "text":
        message_data = {
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": text},
        }
    elif kind == "extended":
        message_data = {
            "typeMessage": "extendedTextMessage",
            "extendedTextMessageData": {"text": text},
        }
    elif kind == "quoted":
        message_data = {
            "typeMessage": "quotedMessage",
            "extendedTextMessageData": {"text": text},
        }
    else:
        raise AssertionError(kind)

    demo.router.route_event(
        {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": IDS.next_message(),
            "senderData": {
                "chatId": chat,
                "sender": sender,
                "senderName": "Sender",
                "chatName": "Chat",
            },
            "messageData": message_data,
        }
    )


def _deliver_buttons(sender: str, chat: str, selected_id: str) -> None:
    button = {"selectedId": selected_id, "selectedDisplayText": "Menu"}
    demo.router.route_event(
        {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": IDS.next_message(),
            "senderData": {
                "chatId": chat,
                "sender": sender,
                "senderName": "Sender",
            },
            "interactiveButtonsResponse": button,
            "messageData": {
                "typeMessage": "interactiveButtonsResponse",
                "interactiveButtonsResponse": button,
            },
        }
    )


def _deliver_poll(sender: str, chat: str) -> None:
    demo.router.route_event(
        {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": IDS.next_message(),
            "senderData": {
                "chatId": chat,
                "sender": sender,
                "senderName": "Sender",
            },
            "messageData": {
                "typeMessage": "pollUpdateMessage",
                "pollMessageData": {
                    "votes": [
                        {
                            "optionName": "Yes",
                            "optionVoters": [sender],
                        }
                    ]
                },
            },
        }
    )


def _onboard(sender: str, chat: str) -> None:
    """Language prompt, then English, which reaches MENU."""

    _deliver(sender, chat, "hello")
    _deliver(sender, chat, "1")


class MenuSendQuotaTest(unittest.TestCase):
    def setUp(self) -> None:
        CLOCK.advance(QUOTA_WINDOW_SECONDS + 1)
        self._mark = len(_RECORDS)
        self.sender = IDS.next_sender()

    def _new(self) -> list[dict]:
        return _counted(_RECORDS[self._mark :])

    def _assert_one_action_then_capped(self, text: str, fragment: str, kind: str = "text") -> None:
        chat = self.sender
        _onboard(self.sender, chat)
        after_onboarding = len(self._new())
        _deliver(self.sender, chat, text, kind=kind)
        after_first = self._new()
        self.assertGreater(
            len(after_first),
            after_onboarding,
            f"the first private menu action {text!r} produced no provider call",
        )
        self.assertTrue(
            any(fragment in record["url"] for record in after_first),
            f"the first {text!r} action never called {fragment}",
        )
        for _ in range(REPEATS - 1):
            _deliver(self.sender, chat, text, kind=kind)
        total = len(self._new())
        self.assertLessEqual(
            total,
            PER_SENDER_PROVIDER_CALLS,
            f"repeating {text!r} caused {total} provider calls; "
            f"per-sender cap is {PER_SENDER_PROVIDER_CALLS}",
        )

    def test_startup_delay_is_not_a_send_quota(self) -> None:
        """The instance delay posted at startup does not cap menu sends."""

        delays = [
            record["body"].get("delaySendMessagesMilliseconds")
            for record in _RECORDS
            if "setSettings" in record["url"]
        ]
        self.assertIn(500, delays)
        self._assert_one_action_then_capped("5", "/sendFileByUrl/")

    def test_repeated_menu_options_share_the_per_sender_cap(self) -> None:
        cases = (
            ("1", "/sendMessage/"),
            ("2", "/sendFileByUrl/"),
            ("3", "/sendFileByUrl/"),
            ("4", "/sendFileByUrl/"),
            ("6", "/sendContact/"),
            ("7", "/sendLocation/"),
            ("8", "/sendPoll/"),
            ("9", "/sendFileByUrl/"),
            ("10", "/sendMessage/"),
            ("12", "/sendMessage/"),
            ("13", "/sendFileByUrl/"),
            ("14", "/sendMessage/"),
            ("15", "/sendInteractiveButtons/"),
            ("16", "/sendMessage/"),
            ("17", "/sendFileByUrl/"),
            ("menu", "/sendFileByUrl/"),
            ("nope", "/sendMessage/"),
        )
        for text, fragment in cases:
            with self.subTest(option=text):
                CLOCK.advance(QUOTA_WINDOW_SECONDS + 1)
                self._mark = len(_RECORDS)
                self.sender = IDS.next_sender()
                self._assert_one_action_then_capped(text, fragment)

    def test_extended_and_quoted_text_use_the_same_cap(self) -> None:
        for kind in ("extended", "quoted"):
            with self.subTest(kind=kind):
                CLOCK.advance(QUOTA_WINDOW_SECONDS + 1)
                self._mark = len(_RECORDS)
                self.sender = IDS.next_sender()
                self._assert_one_action_then_capped("5", "/sendFileByUrl/", kind=kind)

    def test_stop_then_new_session_does_not_refill_the_cap(self) -> None:
        chat = self.sender
        _onboard(self.sender, chat)
        _deliver(self.sender, chat, "stop")
        after_first_stop = len(self._new())
        self.assertGreater(after_first_stop, 2)
        for _ in range(REPEATS):
            _deliver(self.sender, chat, "stop")
            _deliver(self.sender, chat, "hello")
            _deliver(self.sender, chat, "1")
            _deliver(self.sender, chat, "5")
        total = len(self._new())
        self.assertLessEqual(
            total,
            PER_SENDER_PROVIDER_CALLS,
            f"stop/restart cycles caused {total} provider calls",
        )

    def test_group_creation_cycle_is_capped(self) -> None:
        chat = self.sender
        _onboard(self.sender, chat)
        _deliver(self.sender, chat, "11")
        _deliver(self.sender, chat, "1")
        created = [
            record for record in self._new() if "/createGroup/" in record["url"]
        ]
        self.assertGreaterEqual(len(created), 1)
        for _ in range(REPEATS - 1):
            _deliver(self.sender, chat, "11")
            _deliver(self.sender, chat, "1")
        created = [
            record for record in self._new() if "/createGroup/" in record["url"]
        ]
        total = len(self._new())
        self.assertLessEqual(len(created), 1, "createGroup was repeated")
        self.assertLessEqual(total, PER_SENDER_PROVIDER_CALLS)

    def test_poll_updates_are_capped(self) -> None:
        chat = self.sender
        _onboard(self.sender, chat)
        _deliver_poll(self.sender, chat)
        after_first = len(self._new())
        self.assertGreater(after_first, 2)
        for _ in range(REPEATS - 1):
            _deliver_poll(self.sender, chat)
        total = len(self._new())
        self.assertLessEqual(
            total,
            PER_SENDER_PROVIDER_CALLS,
            f"poll updates caused {total} provider calls",
        )

    def test_interactive_menu_button_is_capped(self) -> None:
        chat = self.sender
        _onboard(self.sender, chat)
        _deliver_buttons(self.sender, chat, "1")
        after_first = self._new()
        self.assertTrue(
            any("/sendFileByUrl/" in record["url"] for record in after_first)
        )
        for _ in range(REPEATS - 1):
            _deliver_buttons(self.sender, chat, "1")
        total = len(self._new())
        self.assertLessEqual(total, PER_SENDER_PROVIDER_CALLS)

    def test_second_sender_is_not_blocked_by_the_first_senders_cap(self) -> None:
        first = self.sender
        _onboard(first, first)
        for _ in range(REPEATS):
            _deliver(first, first, "5")
        first_calls = self._new()
        self.assertLessEqual(len(first_calls), PER_SENDER_PROVIDER_CALLS)
        self.assertTrue(
            any(
                "/sendFileByUrl/" in record["url"] and _chat_id(record) == first
                for record in first_calls
            )
        )

        second = IDS.next_sender()
        _onboard(second, second)
        _deliver(second, second, "5")
        combined = self._new()
        self.assertLessEqual(len(combined), GLOBAL_PROVIDER_CALLS)
        self.assertTrue(
            any(
                "/sendFileByUrl/" in record["url"] and _chat_id(record) == second
                for record in combined
            ),
            "a second sender was refused before their own cap was spent",
        )

    def test_global_cap_across_senders(self) -> None:
        senders = [self.sender] + [IDS.next_sender() for _ in range(4)]
        for sender in senders:
            _onboard(sender, sender)
            for _ in range(5):
                _deliver(sender, sender, "5")
        total = len(self._new())
        self.assertLessEqual(
            total,
            GLOBAL_PROVIDER_CALLS,
            f"five senders caused {total} provider calls; "
            f"global cap is {GLOBAL_PROVIDER_CALLS}",
        )

    def test_quota_window_refills_after_it_elapses(self) -> None:
        chat = self.sender
        _onboard(self.sender, chat)
        for _ in range(REPEATS):
            _deliver(self.sender, chat, "5")
        self.assertLessEqual(len(self._new()), PER_SENDER_PROVIDER_CALLS)

        CLOCK.advance(QUOTA_WINDOW_SECONDS + 1)
        opened = len(self._new())
        _onboard(self.sender, chat)
        _deliver(self.sender, chat, "5")
        refilled = len(self._new())
        self.assertGreater(refilled, opened)
        self.assertLessEqual(refilled - opened, PER_SENDER_PROVIDER_CALLS)
        for _ in range(REPEATS):
            _deliver(self.sender, chat, "5")
        self.assertLessEqual(len(self._new()) - opened, PER_SENDER_PROVIDER_CALLS)

    def test_group_repeats_do_not_send_into_the_group(self) -> None:
        members = [self.sender, IDS.next_sender()]
        options = (
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "7",
            "8",
            "9",
            "10",
            "11",
            "12",
            "13",
            "14",
            "15",
            "16",
            "17",
            "menu",
            "nope",
        )
        for member in members:
            _onboard(member, GROUP_CHAT)
            group_after_onboarding = [
                record
                for record in self._new()
                if _chat_id(record) == GROUP_CHAT
            ]
            for option in options:
                for _ in range(5):
                    _deliver(member, GROUP_CHAT, option)
            for _ in range(REPEATS):
                _deliver(member, GROUP_CHAT, "5", kind="extended")
                _deliver(member, GROUP_CHAT, "5", kind="quoted")
            for _ in range(5):
                _deliver_buttons(member, GROUP_CHAT, "1")
                _deliver_poll(member, GROUP_CHAT)
            group_after_flood = [
                record
                for record in self._new()
                if _chat_id(record) == GROUP_CHAT
            ]
            self.assertEqual(
                len(group_after_flood),
                len(group_after_onboarding),
                f"group {GROUP_CHAT} received "
                f"{len(group_after_flood) - len(group_after_onboarding)} "
                f"more provider calls after {member} repeated the menu",
            )
        self.assertLessEqual(len(self._new()), GLOBAL_PROVIDER_CALLS)


if __name__ == "__main__":
    unittest.main()
