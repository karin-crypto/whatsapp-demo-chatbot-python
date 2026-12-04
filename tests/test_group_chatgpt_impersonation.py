"""ChatGPT replies must not be posted into a chat that did not authorize them.

ChatGPT mode is stored on the sender id, and the model reply is sent to
``senderData.chatId`` of whichever notification arrived. These tests drive
``bot.router.route_event`` with Green API ``incomingMessageReceived`` bodies
(the object ``GreenAPIBot.run_forever`` passes to the router) and require
that the model text is sent only for a private chat whose id is the sender.

They fail while a group chat id is an accepted destination.
"""

from __future__ import annotations

import copy
import json

import pytest

import tests.conftest as harness

ATTACKER = "79001110001@c.us"
OTHER_MEMBER = "79001110002@c.us"
GROUP = "120363369140947676@g.us"
OTHER_GROUP = "120363369140947677@g.us"
PROMPT = "Summarize the maintenance notice for the group."


def setup_function() -> None:
    harness.reset_bot_state()


def _incoming(
    chat_id: str,
    sender: str,
    message_data: dict,
    sender_name: str = "Alex",
) -> dict:
    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": "79000000000@c.us",
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": "INBOUND-PLACEHOLDER",
        "senderData": {
            "chatId": chat_id,
            "chatName": "Group" if chat_id.endswith("@g.us") else sender_name,
            "sender": sender,
            "senderName": sender_name,
            "senderContactName": sender_name,
        },
        "messageData": message_data,
    }


def _text(text: str) -> dict:
    return {
        "typeMessage": "textMessage",
        "textMessageData": {"textMessage": text},
    }


def _extended(text: str) -> dict:
    return {
        "typeMessage": "extendedTextMessage",
        "extendedTextMessageData": {
            "text": text,
            "description": "",
            "title": "",
            "previewType": "None",
            "jpegThumbnail": "",
            "forwardingScore": 0,
            "isForwarded": False,
        },
    }


def _quoted(text: str, sender: str) -> dict:
    return {
        "typeMessage": "quotedMessage",
        "extendedTextMessageData": {
            "text": text,
            "stanzaId": "STANZA-PLACEHOLDER",
            "participant": sender,
        },
        "quotedMessage": {
            "stanzaId": "STANZA-PLACEHOLDER",
            "participant": sender,
            "typeMessage": "textMessage",
            "textMessage": "earlier",
        },
    }


def _deliver(event: dict) -> None:
    # Same call GreenAPIBot.run_forever makes with notification["body"].
    harness.demo_bot.bot.router.route_event(event)


def _choose_chatgpt(chat_id: str, sender: str) -> None:
    """Language "1", then menu option 14. Does not require the resulting state."""
    _deliver(_incoming(chat_id, sender, _text("hello")))
    _deliver(_incoming(chat_id, sender, _text("1")))
    _deliver(_incoming(chat_id, sender, _text("14")))
    harness.outbound_requests.clear()
    harness.completion_calls.clear()


def _model_outbound() -> list[dict]:
    found = []
    for request in harness.outbound_requests:
        body = request["body"]
        if harness.MODEL_REPLY in json.dumps(body):
            found.append(
                {
                    "endpoint": request["endpoint"],
                    "chatId": body.get("chatId"),
                    "message": body.get("message"),
                }
            )
    return found


def test_private_chat_receives_its_own_chatgpt_reply() -> None:
    """A private chat, where chat id and sender are the same, still gets the reply."""
    _choose_chatgpt(ATTACKER, ATTACKER)
    state = harness.demo_bot.bot.router.message.state_manager.get_state(ATTACKER)
    assert state is not None and state.name == "CHAT_GPT"
    _deliver(_incoming(ATTACKER, ATTACKER, _text(PROMPT)))

    replies = _model_outbound()
    assert replies == [
        {
            "endpoint": "sendMessage",
            "chatId": ATTACKER,
            "message": harness.MODEL_REPLY,
        }
    ]
    sent_messages = harness.completion_calls[-1]["messages"]
    assert {"role": "user", "content": PROMPT} in sent_messages


@pytest.mark.parametrize(
    "message_data",
    [
        pytest.param(_text(PROMPT), id="text"),
        pytest.param(_extended(PROMPT), id="extended-text"),
        pytest.param(_quoted(PROMPT, ATTACKER), id="quoted"),
        pytest.param(
            {
                "typeMessage": "locationMessage",
                "locationMessageData": {
                    "nameLocation": "Warehouse",
                    "address": "1 Dock Street",
                    "latitude": 51.5,
                    "longitude": -0.1,
                },
            },
            id="location",
        ),
        pytest.param(
            {
                "typeMessage": "contactMessage",
                "contactMessageData": {
                    "displayName": "Pat",
                    "vcard": "BEGIN:VCARD\nVERSION:3.0\nN:Pat\nTEL:79001110009\nEND:VCARD",
                },
            },
            id="contact",
        ),
        pytest.param(
            {
                "typeMessage": "imageMessage",
                "fileMessageData": {
                    "downloadUrl": "",
                    "caption": "diagram",
                    "fileName": "diagram.png",
                    "mimeType": "image/png",
                },
            },
            id="image",
        ),
        pytest.param(
            {
                "typeMessage": "videoMessage",
                "fileMessageData": {
                    "downloadUrl": "",
                    "caption": "clip",
                    "fileName": "clip.mp4",
                    "mimeType": "video/mp4",
                },
            },
            id="video",
        ),
        pytest.param(
            {
                "typeMessage": "documentMessage",
                "fileMessageData": {
                    "downloadUrl": "",
                    "caption": "notes",
                    "fileName": "notes.pdf",
                    "mimeType": "application/pdf",
                },
            },
            id="document",
        ),
        pytest.param(
            {
                "typeMessage": "audioMessage",
                "fileMessageData": {
                    "downloadUrl": "",
                    "mimeType": "audio/ogg",
                },
            },
            id="audio",
        ),
        pytest.param(
            {
                "typeMessage": "pollMessage",
                "pollMessageData": {
                    "name": "When",
                    "options": [{"optionName": "Monday"}, {"optionName": "Tuesday"}],
                },
            },
            id="poll",
        ),
        pytest.param(
            {
                "typeMessage": "pollUpdateMessage",
                "pollMessageData": {
                    "name": "When",
                    "votes": [
                        {"optionName": "Monday", "optionVoters": [ATTACKER]},
                    ],
                },
            },
            id="poll-update",
        ),
    ],
)
def test_group_message_does_not_publish_chatgpt_reply(message_data: dict) -> None:
    """Option 14 and a follow-up in a group must not publish model text there."""
    _choose_chatgpt(GROUP, ATTACKER)
    _deliver(_incoming(GROUP, ATTACKER, copy.deepcopy(message_data)))

    assert _model_outbound() == []


def test_private_chatgpt_session_does_not_answer_in_a_group() -> None:
    """Mode stored for the sender must not authorize a later group chat."""
    _choose_chatgpt(ATTACKER, ATTACKER)
    _deliver(_incoming(GROUP, ATTACKER, _text(PROMPT)))

    assert _model_outbound() == []


def test_chatgpt_enabled_in_one_group_does_not_answer_another_group() -> None:
    _choose_chatgpt(GROUP, ATTACKER)
    _deliver(_incoming(OTHER_GROUP, ATTACKER, _extended(PROMPT)))

    assert _model_outbound() == []


def test_other_member_does_not_inherit_attacker_mode_but_can_start_their_own() -> None:
    """A second member is a separate sender. Their own group prompt is still refused."""
    _choose_chatgpt(GROUP, ATTACKER)
    _deliver(_incoming(GROUP, OTHER_MEMBER, _text("hello"), sender_name="Blair"))
    _deliver(_incoming(GROUP, OTHER_MEMBER, _text("1"), sender_name="Blair"))
    _deliver(_incoming(GROUP, OTHER_MEMBER, _text("14"), sender_name="Blair"))
    harness.outbound_requests.clear()
    harness.completion_calls.clear()
    _deliver(_incoming(GROUP, OTHER_MEMBER, _text(PROMPT), sender_name="Blair"))

    assert _model_outbound() == []
