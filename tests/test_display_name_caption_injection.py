"""Outgoing greetings must not republish a sender display name as WhatsApp formatting.

The language greeting and the stop reply interpolate ``senderData.senderName``
between bold markers and send that string back to ``senderData.chatId``.
A display name is chosen by the person who sends the message. These tests
require both replies to publish only a sanitized name: no asterisks,
underscores, tildes, backticks, or line breaks from the name, and at most
25 characters (the WhatsApp profile-name limit).

``bot.py`` also copies ``senderName`` into ``sendContact`` ``firstName``
(the contact card in the menu option 6 handler). That field is a contact
name, not a formatted caption, and is not covered here.
"""

import json
import os
import unittest
from requests import Response

os.environ["DEBUG"] = "True"
os.environ["DEBUG_USER_ID"] = "placeholder-instance"
os.environ["DEBUG_API_TOKEN_ID"] = "placeholder-token"

CAPTURED_REQUESTS = []

WELCOME_PREFIX = "Welcome to the GREEN API chatbot, "
STOP_PREFIX = "Thank you for using the GREEN API chatbot, "
FORMAT_CHARACTERS = set("*_~`\n\r")
MAX_DISPLAY_NAME_LENGTH = 25

GROUP_CHAT_ID = "120363369140947676@g.us"
PARTICIPANT_ID = "79001234567@c.us"

# Fits in a 25-character WhatsApp profile name and closes the bold marker
# the greeting places around the name, then puts a short link on its own line.
INJECTED_DISPLAY_NAME = "*_\n~`http://a.co/x"


def _response_body(url: str) -> bytes:
    # getSettings is read during WhatsappGptBot startup, which does not pass
    # the demo bot's settings object. Report webhooks already enabled so that
    # startup does not try to change the instance.
    if "/getSettings/" in url:
        return json.dumps(
            {
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
            }
        ).encode()
    # An empty notification queue ends the startup delete loop.
    if "/receiveNotification/" in url:
        return b"null"
    return b'{"idMessage":"placeholder-outgoing"}'


def _fake_session_request(self, method, url, **kwargs):
    CAPTURED_REQUESTS.append(
        {
            "method": method,
            "url": url,
            "json": kwargs.get("json"),
        }
    )
    response = Response()
    response.status_code = 200
    response.url = url
    response.encoding = "utf-8"
    response._content = _response_body(url)
    return response


# The client posts the caption through requests.Session. Replace only that
# transport so startup and sends never leave this process.
from requests.sessions import Session  # noqa: E402

Session.request = _fake_session_request

import bot as bot_module  # noqa: E402
from whatsapp_api_client_python.response import Response as GreenAPIResponse  # noqa: E402


def _sanitized_display_name(raw_name: str) -> str:
    stripped = "".join(character for character in raw_name if character not in FORMAT_CHARACTERS)
    return stripped[:MAX_DISPLAY_NAME_LENGTH]


def _group_text_event(sender_name: str, text: str, sender: str) -> dict:
    """GREEN-API ``incomingMessageReceived`` body for a group text message."""
    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": "79876543210@c.us",
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": "2D9D6721A977D369246509EBE0CE44CA",
        "senderData": {
            "chatId": GROUP_CHAT_ID,
            "chatName": "Group",
            "sender": sender,
            "senderName": sender_name,
            "senderContactName": "",
        },
        "messageData": {
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": text},
        },
    }


def _deliver(event: dict) -> None:
    """Parse one receiveNotification envelope the way ``Bot.run_forever`` does."""
    parsed = GreenAPIResponse(200, json.dumps({"receiptId": 1, "body": event}))
    if not isinstance(parsed.data, dict) or "body" not in parsed.data:
        raise AssertionError("notification envelope was not parsed")
    bot_module.bot.router.route_event(parsed.data["body"])


def _outgoing_texts():
    texts = []
    for call in CAPTURED_REQUESTS:
        body = call["json"] or {}
        text = body.get("caption")
        if text is None:
            text = body.get("message")
        if not isinstance(text, str):
            continue
        texts.append(
            {
                "url": call["url"],
                "chatId": body.get("chatId"),
                "text": text,
            }
        )
    return texts


def _text_containing(prefix: str) -> dict:
    matches = [item for item in _outgoing_texts() if prefix in item["text"]]
    if len(matches) != 1:
        raise AssertionError(
            f"expected one outgoing text containing {prefix!r}, found {matches!r}"
        )
    return matches[0]


def _name_slot(outgoing: str, prefix: str, suffix: str) -> str:
    if not outgoing.startswith(prefix):
        raise AssertionError(f"outgoing text does not start with {prefix!r}: {outgoing!r}")
    rest = outgoing[len(prefix):]
    if suffix:
        suffix_at = rest.find(suffix)
        if suffix_at < 0:
            raise AssertionError(f"outgoing text is missing {suffix!r}: {outgoing!r}")
        rest = rest[:suffix_at]
    return rest


def _assert_name_slot_safe(test_case: unittest.TestCase, slot: str, raw_name: str) -> None:
    for character in FORMAT_CHARACTERS:
        test_case.assertNotIn(
            character,
            slot,
            f"display name introduced {character!r} into the outgoing name slot: {slot!r}",
        )
    body = slot[:-1] if slot.endswith("!") else slot
    expected = _sanitized_display_name(raw_name)
    test_case.assertLessEqual(len(body), MAX_DISPLAY_NAME_LENGTH, slot)
    test_case.assertIn(
        body,
        ("", expected),
        f"name slot {slot!r} is not the sanitized display name {expected!r}",
    )
    if raw_name != expected:
        test_case.assertNotIn(raw_name, slot)


class DisplayNameCaptionInjectionTests(unittest.TestCase):
    def setUp(self):
        CAPTURED_REQUESTS.clear()
        bot_module.bot.router.message.state_manager.storage.clear()

    def _select_language_then_stop(self, sender_name: str, sender: str):
        _deliver(_group_text_event(sender_name, "hello", sender))
        _deliver(_group_text_event(sender_name, "1", sender))
        greeting = _text_containing(WELCOME_PREFIX)
        _deliver(_group_text_event(sender_name, "stop", sender))
        stop = _text_containing(STOP_PREFIX)
        return greeting, stop

    def _assert_published_to_group(self, outgoing: dict):
        self.assertEqual(
            outgoing["chatId"],
            GROUP_CHAT_ID,
            "greeting was not published to the group chat that sent the message",
        )
        self.assertNotEqual(outgoing["chatId"], PARTICIPANT_ID)

    def test_language_greeting_strips_formatting_and_link_breakout(self):
        greeting, _stop = self._select_language_then_stop(
            INJECTED_DISPLAY_NAME, PARTICIPANT_ID
        )
        self._assert_published_to_group(greeting)
        self.assertIn("sendFileByUrl", greeting["url"])
        menu = bot_module.answers_data["menu"]["en"]
        slot = _name_slot(greeting["text"], WELCOME_PREFIX, menu)
        _assert_name_slot_safe(self, slot, INJECTED_DISPLAY_NAME)
        self.assertNotIn("\nhttp://a.co/x", greeting["text"])
        self.assertNotIn(INJECTED_DISPLAY_NAME, greeting["text"])

    def test_stop_reply_strips_formatting_and_link_breakout(self):
        _greeting, stop = self._select_language_then_stop(
            INJECTED_DISPLAY_NAME, "79007654321@c.us"
        )
        self._assert_published_to_group(stop)
        self.assertIn("sendMessage", stop["url"])
        slot = _name_slot(stop["text"], STOP_PREFIX, "")
        _assert_name_slot_safe(self, slot, INJECTED_DISPLAY_NAME)
        self.assertNotIn("\nhttp://a.co/x", stop["text"])
        self.assertNotIn(INJECTED_DISPLAY_NAME, stop["text"])

    def test_plain_display_name_is_not_wrapped_in_bold_markers(self):
        raw_name = "Alice"
        greeting, stop = self._select_language_then_stop(raw_name, "79001112233@c.us")
        menu = bot_module.answers_data["menu"]["en"]
        for outgoing, prefix, suffix in (
            (greeting, WELCOME_PREFIX, menu),
            (stop, STOP_PREFIX, ""),
        ):
            self._assert_published_to_group(outgoing)
            slot = _name_slot(outgoing["text"], prefix, suffix)
            _assert_name_slot_safe(self, slot, raw_name)
            self.assertNotIn(f"*{raw_name}*", outgoing["text"])

    def test_display_name_is_capped_before_it_is_published(self):
        raw_name = "N" * 40
        greeting, stop = self._select_language_then_stop(raw_name, "79004445566@c.us")
        menu = bot_module.answers_data["menu"]["en"]
        for outgoing, prefix, suffix in (
            (greeting, WELCOME_PREFIX, menu),
            (stop, STOP_PREFIX, ""),
        ):
            self._assert_published_to_group(outgoing)
            slot = _name_slot(outgoing["text"], prefix, suffix)
            _assert_name_slot_safe(self, slot, raw_name)
            self.assertNotIn(raw_name, outgoing["text"])


if __name__ == "__main__":
    unittest.main()
