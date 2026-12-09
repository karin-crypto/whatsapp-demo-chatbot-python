"""Group-invite disclosure tests.

These tests exercise the real group-creation handlers and the pinned
whatsapp-chatbot-python 0.9.9 / whatsapp-api-client-python 0.0.53
routing and send path. They fail while a group confirmation publishes
the provider invite link to the chat where the request arrived.

The outbound chat id is taken from the sendMessage request body, so a
fix that checks the incoming chat and then looks that chat up again
still fails when the looked-up chat is a group.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any

os.environ.setdefault("DEBUG", "true")
os.environ.setdefault("DEBUG_USER_ID", "placeholder-instance")
os.environ.setdefault("DEBUG_API_TOKEN_ID", "placeholder-token-not-a-real-secret")
os.environ.setdefault("OPENAI_API_KEY", "placeholder-openai-key")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
os.chdir(REPO_ROOT)

BOT_WID = "71030000000@c.us"
SENDER = "79000000001@c.us"
SOURCE_GROUP = "120363000000000001@g.us"
OTHER_GROUP = "120363000000000002@g.us"
CREATED_GROUP = "120363000000000099@g.us"
INVITE_LINK = "https://chat.whatsapp.com/INVITE-PLACEHOLDER"

_RECORDED: list[dict[str, Any]] = []


class _SequentialChatSenderData(dict):
    """senderData whose chatId changes on each direct lookup.

    json.dumps uses dict.items and therefore sees the stored id. Handler
    code that reads ["chatId"] observes the sequence, one id per read.
    """

    def __init__(self, chat_ids: list[str], **fields: str):
        super().__init__(fields)
        self._chat_ids = list(chat_ids)
        self.reads = 0

    def __getitem__(self, key: str):
        if key == "chatId":
            index = min(self.reads, len(self._chat_ids) - 1)
            self.reads += 1
            return self._chat_ids[index]
        return super().__getitem__(key)


def _endpoint(url: str) -> str:
    for name in (
        "createGroup",
        "sendMessage",
        "setGroupPicture",
        "getSettings",
        "sendFileByUrl",
        "sendContact",
        "setSettings",
        "receiveNotification",
        "deleteNotification",
    ):
        if f"/{name}/" in url:
            return name
    return "other"


def _install_transport() -> None:
    from requests import Session

    def fake_request(self, method, url, **kwargs):
        body = kwargs.get("json")
        if body is None:
            body = kwargs.get("data")
        _RECORDED.append({"method": method, "url": url, "body": body})
        endpoint = _endpoint(url)
        if endpoint == "getSettings":
            payload = {
                "wid": BOT_WID,
                "incomingWebhook": "yes",
                "outgoingMessageWebhook": "yes",
                "outgoingAPIMessageWebhook": "yes",
            }
        elif endpoint == "createGroup":
            payload = {
                "created": True,
                "chatId": CREATED_GROUP,
                "groupInviteLink": INVITE_LINK,
            }
        elif endpoint == "setGroupPicture":
            payload = {"setGroupPicture": True}
        elif endpoint in {"sendMessage", "sendFileByUrl", "sendContact"}:
            payload = {"idMessage": "placeholder-outgoing-id"}
        elif endpoint == "receiveNotification":
            payload = None
        else:
            payload = {"saveSettings": True}
        class _Response:
            def __init__(self, status_code: int, text: str):
                self.status_code = status_code
                self.text = text

        text = "null" if payload is None else json.dumps(payload)
        return _Response(200, text)

    Session.request = fake_request  # type: ignore[method-assign]


_install_transport()

import bot  # noqa: E402
from internal.utils import LANGUAGE_CODE_KEY, LAST_INTERACTION_KEY, States  # noqa: E402


def _event(
    chat_id: str | _SequentialChatSenderData,
    text: str,
    type_message: str = "textMessage",
) -> dict:
    if isinstance(chat_id, _SequentialChatSenderData):
        sender_data: dict = chat_id
    else:
        sender_data = {
            "chatId": chat_id,
            "chatName": "Group" if str(chat_id).endswith("@g.us") else "Requester",
            "sender": SENDER,
            "senderName": "Requester",
            "senderContactName": "Requester",
        }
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
            "extendedTextMessageData": {"text": text},
        }
    else:
        raise AssertionError(f"unsupported type {type_message}")
    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": BOT_WID,
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": "PLACEHOLDER_MESSAGE_ID",
        "senderData": sender_data,
        "messageData": message_data,
    }


def _calls(endpoint: str) -> list[dict]:
    return [call for call in _RECORDED if _endpoint(call["url"]) == endpoint]


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _chat_id(body: Any) -> str:
    if isinstance(body, dict):
        chat_id = body.get("chatId")
        if isinstance(chat_id, str):
            return chat_id
    return ""


def _invite_deliveries() -> list[str]:
    """Chat ids of outbound requests whose body contains the invite link."""
    destinations = []
    for call in _RECORDED:
        if any(INVITE_LINK in text for text in _strings(call["body"])):
            destinations.append(_chat_id(call["body"]))
    return destinations


def _assert_invite_stays_with_requester() -> None:
    """The invite may reach only the requester, or the group created for them."""
    allowed = {SENDER, CREATED_GROUP}
    for chat_id in _invite_deliveries():
        if chat_id not in allowed:
            raise AssertionError(
                "group invite was sent to "
                f"{chat_id or 'a request with no chat id'}, outside the "
                "requester's private chat and the group created for that requester"
            )
    for call in _calls("createGroup"):
        participants = set(call["body"]["chatIds"])
        extra = participants - {BOT_WID, SENDER}
        if extra:
            raise AssertionError(f"createGroup included {extra}")


def _reset_state() -> None:
    _RECORDED.clear()
    bot.bot.router.message.state_manager.storage.clear()


def _arm_group_creation(sender: str = SENDER) -> None:
    state_manager = bot.bot.router.message.state_manager
    state_manager.set_state(sender, States.GROUP_CREATION.value)
    state_manager.set_state_data(
        sender,
        {
            LANGUAGE_CODE_KEY: "en",
            LAST_INTERACTION_KEY: 2_000_000_000,
        },
    )


def _route(event: dict) -> None:
    bot.bot.router.route_event(event)


class GroupInviteDisclosureTest(unittest.TestCase):
    def setUp(self) -> None:
        _reset_state()

    def test_menu_walk_in_group_does_not_publish_invite(self) -> None:
        for text in ("hello", "1", "11", "1"):
            _route(_event(SOURCE_GROUP, text))

        _assert_invite_stays_with_requester()

    def test_text_confirmation_from_group_does_not_publish_invite(self) -> None:
        _arm_group_creation()
        _route(_event(SOURCE_GROUP, "1"))
        _assert_invite_stays_with_requester()

    def test_extended_text_confirmation_from_group_does_not_publish_invite(self) -> None:
        _arm_group_creation()
        _route(_event(SOURCE_GROUP, "1", type_message="extendedTextMessage"))
        _assert_invite_stays_with_requester()

    def test_quoted_confirmation_from_group_does_not_publish_invite(self) -> None:
        _arm_group_creation()
        _route(_event(SOURCE_GROUP, "1", type_message="quotedMessage"))
        _assert_invite_stays_with_requester()

    def test_reread_chat_id_is_not_used_as_the_invite_destination(self) -> None:
        """First lookup is the source group; every later lookup is another group.

        The unfixed handler looks the chat id up when it sends. A fix that
        checks once and then looks the chat id up again for the send still
        publishes the invite to a group.
        """
        sender_data = _SequentialChatSenderData(
            [SOURCE_GROUP, OTHER_GROUP],
            chatId=SOURCE_GROUP,
            chatName="Group",
            sender=SENDER,
            senderName="Requester",
            senderContactName="Requester",
        )
        _arm_group_creation()
        _route(_event(sender_data, "1"))
        _assert_invite_stays_with_requester()
        leaked_to = set(_invite_deliveries())
        self.assertTrue(
            leaked_to.isdisjoint({SOURCE_GROUP, OTHER_GROUP}),
            f"invite was sent to a looked-up group chat: {leaked_to}",
        )

    def test_private_chat_confirmation_still_delivers_invite_to_sender(self) -> None:
        _arm_group_creation()
        _route(_event(SENDER, "1"))
        self.assertTrue(_calls("createGroup"))
        participants = set(_calls("createGroup")[0]["body"]["chatIds"])
        self.assertEqual(participants, {BOT_WID, SENDER})
        self.assertIn(SENDER, _invite_deliveries())
        _assert_invite_stays_with_requester()


if __name__ == "__main__":
    unittest.main()
