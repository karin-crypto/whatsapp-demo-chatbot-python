"""Contact replies must not publish a sender's phone number outside their private chat.

Menu option 6 builds a contact card from the sender id and hands it to the
provider send-contact method. These tests drive that handler through the same
notification queue unwrap and router the bot uses. They fail while a group or
any other chat that is not the sender's private chat is given that number.

The HTTP client is stubbed so the test records the request body the installed
whatsapp-api-client-python sending methods actually build. No request is sent.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

os.environ["DEBUG"] = "True"
os.environ["DEBUG_USER_ID"] = "placeholder-instance"
os.environ["DEBUG_API_TOKEN_ID"] = "placeholder-token"

import requests
from whatsapp_api_client_python.response import Response

HTTP_CALLS: list[dict] = []


class _StubResponse:
    status_code = 200
    text = "{}"


def _stub_request(self, method, url, **kwargs):
    HTTP_CALLS.append(
        {
            "method": method,
            "url": url,
            "json": kwargs.get("json"),
        }
    )
    response = _StubResponse()
    # WhatsappGptBot starts GreenAPIBot without a settings dict, so startup
    # calls getSettings. Return webhooks already enabled and nothing else.
    if "getSettings/" in url:
        response.text = json.dumps(
            {
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
            }
        )
    return response


_SESSION_PATCH = patch.object(requests.Session, "request", _stub_request)
_SESSION_PATCH.start()

import bot as demo_bot  # noqa: E402


def _text_webhook(sender: str, chat_id: str, text: str, sender_name: str, type_message: str = "textMessage"):
    message_data: dict
    if type_message == "textMessage":
        message_data = {
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": text},
        }
    elif type_message == "extendedTextMessage":
        message_data = {
            "typeMessage": "extendedTextMessage",
            "extendedTextMessageData": {"text": text},
        }
    elif type_message == "quotedMessage":
        message_data = {
            "typeMessage": "quotedMessage",
            "extendedTextMessageData": {
                "text": text,
                "stanzaId": "quoted-stanza",
                "participant": sender,
            },
            "quotedMessage": {
                "stanzaId": "quoted-stanza",
                "participant": sender,
                "typeMessage": "textMessage",
                "textMessage": "quoted",
            },
        }
    else:
        raise AssertionError(f"unsupported type {type_message}")

    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": "10000000000@c.us",
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": "INBOUND-1",
        "senderData": {
            "chatId": chat_id,
            "chatName": "chat",
            "sender": sender,
            "senderName": sender_name,
            "senderContactName": sender_name,
        },
        "messageData": message_data,
    }


class _RereadChatId(dict):
    """senderData whose chatId changes on every lookup.

    A fix that reads the chat id to decide the chat is private, then reads it
    again for sendContact, must still send only to the chat id it authorized.
    """

    def __init__(self, *args, chat_ids: list[str], **kwargs):
        super().__init__(*args, **kwargs)
        self._chat_ids = list(chat_ids)
        self._reads = 0

    def __getitem__(self, key):
        if key == "chatId":
            index = min(self._reads, len(self._chat_ids) - 1)
            self._reads += 1
            return self._chat_ids[index]
        return super().__getitem__(key)


def _deliver_queue_body(body: dict) -> None:
    """Unwrap one receiveNotification payload the way Bot.run_forever does."""

    queued = Response(200, json.dumps({"receiptId": 1, "body": body}))
    if not queued.data:
        raise AssertionError("receiveNotification payload was empty")
    notification = queued.data
    demo_bot.bot.router.route_event(notification["body"])


def _open_menu(sender: str, chat_id: str, sender_name: str) -> None:
    """Walk the real language flow until this sender is in the MENU state."""

    _deliver_queue_body(
        _text_webhook(sender, chat_id, "hello", sender_name)
    )
    _deliver_queue_body(
        _text_webhook(sender, chat_id, "1", sender_name)
    )
    state = demo_bot.bot.router.message.state_manager.get_state(sender)
    if state is None or state.name != "MENU":
        raise AssertionError(f"sender did not reach MENU, state={state}")


def _phone_of(sender: str) -> str:
    return sender.split("@")[0]


def _calls_after(start: int) -> list[dict]:
    return HTTP_CALLS[start:]


def _body_text(call: dict) -> str:
    payload = call.get("json")
    if payload is None:
        return ""
    return json.dumps(payload)


class ContactPhoneDisclosureTests(unittest.TestCase):
    def _assert_phone_stays_in_private_chat(self, calls: list[dict], sender: str) -> None:
        phone = _phone_of(sender)
        private_chat = sender
        for call in calls:
            payload = call.get("json") or {}
            chat_id = payload.get("chatId")
            blob = _body_text(call)
            if phone in blob:
                self.assertEqual(
                    chat_id,
                    private_chat,
                    f"sender phone {phone} was placed in a request for {chat_id}: {blob}",
                )
            self.assertNotIn(
                "@g.us",
                str(chat_id),
                f"group chat received a send from the contact handler: {blob}",
            )

    def _assert_contact_sent_only_to_sender(self, calls: list[dict], sender: str, sender_name: str) -> None:
        phone = _phone_of(sender)
        contacts = [
            call
            for call in calls
            if "/sendContact/" in call["url"]
        ]
        self.assertEqual(
            len(contacts),
            1,
            f"private chat should receive one contact card, calls={calls}",
        )
        payload = contacts[0]["json"]
        self.assertEqual(payload["chatId"], sender)
        self.assertEqual(payload["contact"]["phoneContact"], phone)
        self.assertEqual(payload["contact"]["firstName"], sender_name)
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_private_chat_still_receives_the_senders_contact(self) -> None:
        sender = "15550001001@c.us"
        name = "Private User"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(sender, sender, "6", name))

        self._assert_contact_sent_only_to_sender(_calls_after(start), sender, name)

    def test_group_text_command_does_not_publish_sender_phone(self) -> None:
        sender = "15550001002@c.us"
        name = "Group Victim"
        group = "120363000000000002@g.us"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(sender, group, "6", name))

        calls = _calls_after(start)
        self.assertFalse(
            calls,
            f"group command must be skipped before any send, calls={calls}",
        )
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_group_command_with_spaces_does_not_publish_sender_phone(self) -> None:
        sender = "15550001003@c.us"
        name = "Spaced Victim"
        group = "120363000000000003@g.us"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(sender, group, "  6  ", name))

        calls = _calls_after(start)
        self.assertFalse(calls, f"spaced group command was sent, calls={calls}")
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_group_extended_text_command_does_not_publish_sender_phone(self) -> None:
        sender = "15550001004@c.us"
        name = "Extended Victim"
        group = "120363000000000004@g.us"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(
            _text_webhook(
                sender,
                group,
                "6",
                name,
                type_message="extendedTextMessage",
            )
        )

        calls = _calls_after(start)
        self.assertFalse(calls, f"extended-text group command was sent, calls={calls}")
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_group_quoted_command_does_not_publish_sender_phone(self) -> None:
        sender = "15550001005@c.us"
        name = "Quoted Victim"
        group = "120363000000000005@g.us"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(
            _text_webhook(
                sender,
                group,
                "6",
                name,
                type_message="quotedMessage",
            )
        )

        calls = _calls_after(start)
        self.assertFalse(calls, f"quoted group command was sent, calls={calls}")
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_menu_opened_inside_the_group_still_does_not_publish_phone(self) -> None:
        sender = "15550001006@c.us"
        name = "In Group Victim"
        group = "120363000000000006@g.us"
        _open_menu(sender, group, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(sender, group, "6", name))

        calls = _calls_after(start)
        self.assertFalse(
            calls,
            f"contact action in the group must not send, calls={calls}",
        )
        phone = _phone_of(sender)
        for call in calls:
            self.assertNotIn(phone, _body_text(call))

    def test_other_persons_chat_does_not_receive_sender_phone(self) -> None:
        sender = "15550001007@c.us"
        name = "Misdirected Victim"
        other_chat = "15550001999@c.us"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(sender, other_chat, "6", name))

        calls = _calls_after(start)
        self.assertFalse(
            calls,
            f"contact must not be sent to a different private chat, calls={calls}",
        )
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_broadcast_chat_does_not_publish_sender_phone(self) -> None:
        sender = "15550001008@c.us"
        name = "Broadcast Victim"
        broadcast = "15550001008-status@broadcast"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(sender, broadcast, "6", name))

        calls = _calls_after(start)
        self.assertFalse(calls, f"broadcast chat received a send, calls={calls}")
        self._assert_phone_stays_in_private_chat(calls, sender)

    def test_reread_chat_id_cannot_redirect_contact_after_private_check(self) -> None:
        """First chatId lookup is the sender's private chat; later lookups are a group.

        sendContact has to use the chat id that was authorized. Reading
        notification.chat again and sending to whatever it returns now must
        not publish the phone number.
        """

        sender = "15550001009@c.us"
        name = "Reread Victim"
        group = "120363000000000009@g.us"
        _open_menu(sender, sender, name)
        start = len(HTTP_CALLS)

        body = _text_webhook(sender, sender, "6", name)
        body["senderData"] = _RereadChatId(body["senderData"], chat_ids=[sender, group, group, group])
        demo_bot.bot.router.route_event(body)

        calls = _calls_after(start)
        for call in calls:
            payload = call.get("json") or {}
            self.assertNotEqual(
                payload.get("chatId"),
                group,
                f"contact handler re-read the chat id and sent to the group: {payload}",
            )
            if _phone_of(sender) in _body_text(call):
                self.assertEqual(payload.get("chatId"), sender)
        contacts = [call for call in calls if "/sendContact/" in call["url"]]
        for call in contacts:
            self.assertEqual(call["json"]["chatId"], sender)
            self.assertEqual(call["json"]["contact"]["phoneContact"], _phone_of(sender))

    def test_second_member_command_does_not_publish_first_members_phone(self) -> None:
        victim = "15550001010@c.us"
        victim_name = "Stored Victim"
        other = "15550001011@c.us"
        group = "120363000000000010@g.us"
        _open_menu(victim, victim, victim_name)
        start = len(HTTP_CALLS)

        _deliver_queue_body(_text_webhook(other, group, "6", "Other Member"))

        calls = _calls_after(start)
        for call in calls:
            self.assertNotIn(_phone_of(victim), _body_text(call))
            contact = (call.get("json") or {}).get("contact") or {}
            self.assertNotEqual(contact.get("phoneContact"), _phone_of(victim))


if __name__ == "__main__":
    unittest.main()
