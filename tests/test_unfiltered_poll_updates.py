"""Poll updates from a group must not touch a sender's private session.

These tests drive the notification body through the same routing the running
bot uses (whatsapp-chatbot-python 0.9.9 Bot.run_forever: receiveNotification
data["body"] -> Router.route_event). They fail while a group vote can reset
or create session state and while the bot answers that vote in the group.

Run from the repository root:

    python3 -m pip install -r requirements.txt
    python3 -m unittest tests.test_unfiltered_poll_updates -v
"""

from __future__ import annotations

import os
import unittest
from importlib.metadata import version
from pathlib import Path
from time import time

os.environ["DEBUG"] = "true"
os.environ["DEBUG_USER_ID"] = "instance-id-placeholder"
os.environ["DEBUG_API_TOKEN_ID"] = "instance-token-placeholder"
os.environ["OPENAI_API_KEY"] = ""

REPO_ROOT = Path(__file__).resolve().parents[1]
os.chdir(REPO_ROOT)

if version("whatsapp-chatbot-python") != "0.9.9":
    raise RuntimeError("tests must run against whatsapp-chatbot-python 0.9.9")
if version("whatsapp-chatgpt-python") != "1.0.0":
    raise RuntimeError("tests must run against whatsapp-chatgpt-python 1.0.0")
if version("whatsapp-api-client-python") != "0.0.53":
    raise RuntimeError("tests must run against whatsapp-api-client-python 0.0.53")

import requests
from whatsapp_api_client_python.API import GreenApi
from whatsapp_api_client_python.response import Response

HTTP_CALLS: list[dict] = []


def _reject_real_http(self, method, url, **kwargs):
    raise AssertionError(f"unexpected real HTTP {method} {url}")


requests.Session.request = _reject_real_http


def _fake_green_request(self, method, url, payload=None, files=None):
    HTTP_CALLS.append({"method": method, "url": url, "payload": payload})
    if "receiveNotification" in url:
        return Response(200, "null")
    if "getSettings" in url:
        return Response(
            200,
            "{"
            '"incomingWebhook":"yes",'
            '"outgoingMessageWebhook":"yes",'
            '"outgoingAPIMessageWebhook":"yes"'
            "}",
        )
    if "setSettings" in url or "deleteNotification" in url:
        return Response(200, '{"result":true}')
    if "send" in url.lower():
        return Response(200, '{"idMessage":"outbound-placeholder"}')
    return Response(200, "{}")


GreenApi.request = _fake_green_request

import bot as demo_bot
from internal.utils import LANGUAGE_CODE_KEY, LAST_INTERACTION_KEY, States
from whatsapp_chatgpt_python.models import GPTSessionData


def _disabled_openai(*_args, **_kwargs):
    raise RuntimeError("openai disabled in test")


demo_bot.gpt_bot.openai_client.chat.completions.create = _disabled_openai

# Documented group poll-update shape: senderData.sender is the voter and
# senderData.chatId is the group. Option names match the bot's own English
# poll so a handler that ignores stanza id still has something to answer.
GROUP_CHAT = "120363000000000001@g.us"
FOREIGN_STANZA = "BAE5NOTSENTBYBOT0001"
VOTER = "10000000001@c.us"
PRIVATE_CHAT = VOTER


def _poll_update(chat_id: str, sender: str = VOTER) -> dict:
    return {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {
            "idInstance": 7103000000,
            "wid": "10000000000@c.us",
            "typeInstance": "whatsapp",
        },
        "timestamp": 1732268220,
        "idMessage": "2D9D6721A977D369246509EBE0CE44CA",
        "senderData": {
            "chatId": chat_id,
            "chatName": "Group" if chat_id.endswith("@g.us") else "Voter",
            "sender": sender,
            "senderName": "Voter",
            "senderContactName": "Voter",
        },
        "messageData": {
            "typeMessage": "pollUpdateMessage",
            "pollMessageData": {
                "stanzaId": FOREIGN_STANZA,
                "name": "Unrelated poll",
                "votes": [
                    {"optionName": "Yes", "optionVoters": [sender]},
                    {"optionName": "No", "optionVoters": []},
                    {"optionName": "Difficult to answer", "optionVoters": []},
                ],
                "multipleAnswers": False,
            },
        },
    }


def _deliver(body: dict) -> None:
    """Perform the steps Bot.run_forever takes once receiveNotification returns."""
    queue_item = {"receiptId": 1, "body": body}
    response = queue_item
    demo_bot.bot.router.route_event(response["body"])


def _state_manager():
    return demo_bot.bot.router.message.state_manager


def _snapshot(sender: str):
    state = _state_manager().get_state(sender)
    if state is None:
        return None
    data = None if state.data is None else dict(state.data)
    return (state.name, data)


def _seed(sender: str, name: str, data: dict) -> None:
    manager = _state_manager()
    manager.delete_state(sender)
    manager.set_state(sender, name)
    manager.set_state_data(sender, dict(data))


def _sends_since(start: int) -> list[dict]:
    return [call for call in HTTP_CALLS[start:] if "/send" in call["url"].lower()]


def _assert_foreign_poll_ignored(test, sender, before, start, private_messages, private_activity) -> None:
    """Every effect of a poll this bot did not send. One failure lists all of them."""
    problems = []
    after = _snapshot(sender)
    if after != before:
        problems.append(f"session changed from {before!r} to {after!r}")
    sends = _sends_since(start)
    if sends:
        problems.append(f"outbound messages: {sends!r}")
    if GROUP_CHAT in demo_bot.gpt_bot.sessions:
        problems.append("ChatGPT session was created for the group chat")
    stored = demo_bot.gpt_bot.sessions.get(PRIVATE_CHAT)
    if (
        stored is None
        or stored.messages != private_messages
        or stored.last_activity != private_activity
    ):
        actual = None if stored is None else (stored.messages, stored.last_activity)
        problems.append(
            f"private ChatGPT history changed from {private_messages!r} / {private_activity} to {actual!r}"
        )
    test.assertFalse(problems, "; ".join(problems))


class UnfilteredPollUpdateTests(unittest.TestCase):
    def test_startup_settings_subscribe_to_poll_updates(self) -> None:
        settings_calls = [call for call in HTTP_CALLS if "setSettings" in call["url"]]
        self.assertTrue(settings_calls, "bot did not push instance settings at startup")
        payload = settings_calls[-1]["payload"]
        self.assertEqual(payload.get("incomingWebhook"), "yes")
        self.assertEqual(payload.get("pollMessageWebhook"), "yes")

    def test_vote_does_not_create_session_or_prompt_for_a_stranger(self) -> None:
        for chat_id in (GROUP_CHAT, PRIVATE_CHAT):
            with self.subTest(chat=chat_id):
                _state_manager().delete_state(VOTER)
                demo_bot.gpt_bot.sessions.clear()
                self.assertIsNone(_snapshot(VOTER))
                start = len(HTTP_CALLS)

                _deliver(_poll_update(chat_id))

                problems = []
                if _snapshot(VOTER) is not None:
                    problems.append(
                        f"vote created a session {_snapshot(VOTER)!r} for someone who never messaged the bot"
                    )
                sends = _sends_since(start)
                if sends:
                    problems.append(f"vote sent {sends!r}")
                if demo_bot.gpt_bot.sessions:
                    problems.append(
                        f"vote created ChatGPT sessions {list(demo_bot.gpt_bot.sessions)!r}"
                    )
                self.assertFalse(problems, "; ".join(problems))

    def test_idle_private_session_survives_unsolicited_poll(self) -> None:
        idle_at = int(time()) - 301
        cases = (
            States.INITIAL.value,
            States.MENU.value,
            States.GROUP_CREATION.value,
            States.CHAT_GPT.value,
        )
        for state_name in cases:
            for chat_id in (GROUP_CHAT, PRIVATE_CHAT):
                with self.subTest(state=state_name, chat=chat_id):
                    data = {
                        LAST_INTERACTION_KEY: idle_at,
                        LANGUAGE_CODE_KEY: "en",
                        "private_topic": f"keep-{state_name}",
                    }
                    _seed(VOTER, state_name, data)
                    before = _snapshot(VOTER)
                    private_history = [
                        {"role": "user", "content": "private topic keep-me"},
                        {"role": "assistant", "content": "private reply keep-me"},
                    ]
                    demo_bot.gpt_bot.sessions.clear()
                    demo_bot.gpt_bot.sessions[PRIVATE_CHAT] = GPTSessionData(
                        messages=[dict(message) for message in private_history],
                        last_activity=idle_at,
                    )
                    start = len(HTTP_CALLS)

                    _deliver(_poll_update(chat_id))

                    _assert_foreign_poll_ignored(
                        self, VOTER, before, start, private_history, idle_at
                    )

    def test_active_session_is_not_answered_from_a_foreign_poll(self) -> None:
        # Recent, but not equal to "now", so a handler that rewrites the
        # timestamp is visible even when that rewrite happens in the same second.
        recent = int(time()) - 30
        cases = (
            States.MENU.value,
            States.INITIAL.value,
            States.GROUP_CREATION.value,
            States.CHAT_GPT.value,
        )
        for state_name in cases:
            for chat_id in (GROUP_CHAT, PRIVATE_CHAT):
                with self.subTest(state=state_name, chat=chat_id):
                    data = {
                        LAST_INTERACTION_KEY: recent,
                        LANGUAGE_CODE_KEY: "en",
                        "private_topic": f"active-{state_name}",
                    }
                    _seed(VOTER, state_name, data)
                    before = _snapshot(VOTER)
                    private_history = [{"role": "user", "content": "private topic keep-me"}]
                    demo_bot.gpt_bot.sessions.clear()
                    demo_bot.gpt_bot.sessions[PRIVATE_CHAT] = GPTSessionData(
                        messages=[dict(message) for message in private_history],
                        last_activity=recent,
                    )
                    start = len(HTTP_CALLS)

                    _deliver(_poll_update(chat_id))

                    _assert_foreign_poll_ignored(
                        self, VOTER, before, start, private_history, recent
                    )


if __name__ == "__main__":
    unittest.main()
