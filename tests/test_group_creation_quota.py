"""Group creation from the demo menu must be bounded.

An incoming WhatsApp text is delivered by ``GreenAPIBot.run_forever`` to
``Router.route_event`` (whatsapp-chatbot-python 0.9.9). Menu option 11 then
option 1 calls ``Groups.createGroup`` on the linked account. These tests
drive that route. They fail while every confirmation creates another group.

Required limits, read at the moment of creation:

* ``PER_SENDER_GROUP_LIMIT`` groups for one sender, kept even after the
  sender's chat state is wiped (``stop`` or the 300s inactivity reset).
* ``GLOBAL_DAILY_GROUP_CAP`` groups across every sender in a window of
  ``DAILY_WINDOW_SECONDS``. The window is ``time.time()`` on the ``time``
  module (the same clock as ``internal.utils.time``). Tests replace both
  with one clock. After the window, new senders may create again. A sender
  who already used their own allowance may not.

The only ``createGroup`` call site is ``group_creation_1_option_handler``.
Interactive buttons, polls, and the other menu options do not create
groups and are not part of this quota.
"""

from __future__ import annotations

import time

import pytest

import bot
from internal.utils import States
from tests.green_api_standin import BOT_WID, recorder

PER_SENDER_GROUP_LIMIT = 1
GLOBAL_DAILY_GROUP_CAP = 3
DAILY_WINDOW_SECONDS = 24 * 60 * 60
MENU_MARKER = "*11*. Create group with bot"


@pytest.fixture(autouse=True)
def _reset_sender_storage():
    recorder.clear()
    bot.bot.router.message.state_manager.storage.clear()
    yield


def _event(sender: str, text: str, type_message: str) -> dict:
    message_data: dict = {"typeMessage": type_message}
    if type_message == "textMessage":
        message_data["textMessageData"] = {"textMessage": text}
    elif type_message in ("extendedTextMessage", "quotedMessage"):
        # Notification.get_message_text reads this field for both types.
        message_data["extendedTextMessageData"] = {"text": text}
    else:
        raise AssertionError(f"unsupported message type {type_message}")
    return {
        "typeWebhook": "incomingMessageReceived",
        "idMessage": f"in-{sender}-{text}-{type_message}",
        "senderData": {
            "chatId": sender,
            "sender": sender,
            "senderName": "Outside User",
        },
        "messageData": message_data,
    }


def deliver(sender: str, text: str, type_message: str = "textMessage") -> None:
    """Hand one incoming message to the same router ``run_forever`` calls."""
    bot.bot.router.route_event(_event(sender, text, type_message))


def onboard(sender: str) -> None:
    deliver(sender, "hello")
    deliver(sender, "1")


def confirm_group(sender: str, type_message: str = "textMessage") -> None:
    deliver(sender, "11")
    deliver(sender, "1", type_message=type_message)


def create_group_calls() -> list[dict]:
    return [call for call in recorder.calls if call["endpoint"] == "createGroup"]


def calls_after(mark: int) -> list[dict]:
    return recorder.calls[mark:]


def sender_state_name(sender: str) -> str | None:
    state = bot.bot.router.message.state_manager.get_state(sender)
    if state is None:
        return None
    return state.name


def assert_group_for(sender: str, call: dict) -> None:
    assert call["method"] == "POST"
    assert call["endpoint"] == "createGroup"
    assert call["body"]["groupName"] == bot.answers_data["group_name"]["en"]
    assert call["body"]["chatIds"] == [BOT_WID, sender]


def assert_no_group_side_effects(calls: list[dict], sender: str) -> None:
    """A refusal must not create a group or change one before the reply."""
    assert [call for call in calls if call["endpoint"] == "createGroup"] == []
    assert [call for call in calls if call["endpoint"] == "setGroupPicture"] == []
    group_messages = [
        call
        for call in calls
        if call["endpoint"] == "sendMessage"
        and str(call["body"].get("chatId", "")).endswith("@g.us")
    ]
    assert group_messages == []
    reply_text = []
    for call in calls:
        chat_id = call["body"].get("chatId")
        if chat_id != sender:
            continue
        if call["endpoint"] == "sendMessage" and call["body"].get("message"):
            reply_text.append(call["body"]["message"])
        if call["endpoint"] == "sendFileByUrl" and call["body"].get("caption"):
            reply_text.append(call["body"]["caption"])
    assert reply_text, "refusal sent no menu reply to the sender"
    assert any(MENU_MARKER in text for text in reply_text)
    assert all("successfully created" not in text for text in reply_text)
    assert sender_state_name(sender) == States.MENU.value


def test_one_confirmation_creates_one_group_for_that_sender():
    sender = "79000000001@c.us"
    onboard(sender)
    confirm_group(sender)

    created = create_group_calls()
    assert len(created) == 1
    assert_group_for(sender, created[0])
    assert sender_state_name(sender) == States.MENU.value
    sent = [
        call["body"].get("message", "")
        for call in recorder.calls
        if call["endpoint"] == "sendMessage" and call["body"].get("chatId") == sender
    ]
    assert any("invite-placeholder-1" in text for text in sent)


def test_repeating_the_menu_does_not_create_another_group():
    sender = "79000000002@c.us"
    onboard(sender)
    confirm_group(sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT

    mark = len(recorder.calls)
    confirm_group(sender)
    assert_no_group_side_effects(calls_after(mark), sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT

    mark = len(recorder.calls)
    deliver(sender, "1")
    assert [c for c in calls_after(mark) if c["endpoint"] == "createGroup"] == []


def test_limit_is_shared_by_text_extended_and_quoted_messages():
    sender = "79000000003@c.us"
    onboard(sender)
    deliver(sender, "11", type_message="extendedTextMessage")
    deliver(sender, "1", type_message="extendedTextMessage")
    created = create_group_calls()
    assert len(created) == PER_SENDER_GROUP_LIMIT
    assert_group_for(sender, created[0])

    mark = len(recorder.calls)
    deliver(sender, "11", type_message="quotedMessage")
    deliver(sender, "1", type_message="quotedMessage")
    assert_no_group_side_effects(calls_after(mark), sender)

    mark = len(recorder.calls)
    deliver(sender, "11", type_message="textMessage")
    deliver(sender, "  1  ", type_message="textMessage")
    assert [c for c in calls_after(mark) if c["endpoint"] == "createGroup"] == []
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT


def test_another_sender_can_create_until_the_global_cap():
    first = "79000000011@c.us"
    second = "79000000012@c.us"
    third = "79000000013@c.us"
    fourth = "79000000014@c.us"

    for sender in (first, second, third):
        onboard(sender)
        confirm_group(sender)
        assert_group_for(sender, create_group_calls()[-1])

    assert len(create_group_calls()) == GLOBAL_DAILY_GROUP_CAP

    mark = len(recorder.calls)
    onboard(fourth)
    confirm_group(fourth)
    assert_no_group_side_effects(calls_after(mark), fourth)
    assert len(create_group_calls()) == GLOBAL_DAILY_GROUP_CAP


def test_refusing_one_sender_does_not_create_a_group_for_someone_else():
    blocked = "79000000021@c.us"
    allowed = "79000000022@c.us"
    onboard(blocked)
    confirm_group(blocked)

    mark = len(recorder.calls)
    confirm_group(blocked)
    refused = calls_after(mark)
    assert [call for call in refused if call["endpoint"] == "createGroup"] == []
    assert all(allowed not in call["body"].get("chatIds", []) for call in refused)

    confirm_group(allowed)
    created = create_group_calls()
    assert len(created) == 2
    assert_group_for(blocked, created[0])
    assert_group_for(allowed, created[1])


def test_declining_then_confirming_uses_the_one_allowance():
    sender = "79000000031@c.us"
    onboard(sender)
    deliver(sender, "11")
    deliver(sender, "0")
    assert create_group_calls() == []
    assert sender_state_name(sender) == States.MENU.value

    confirm_group(sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT
    assert_group_for(sender, create_group_calls()[0])

    mark = len(recorder.calls)
    confirm_group(sender)
    assert_no_group_side_effects(calls_after(mark), sender)


def test_allowance_survives_stop_wiping_sender_state():
    sender = "79000000041@c.us"
    onboard(sender)
    confirm_group(sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT

    deliver(sender, "stop")
    assert sender_state_name(sender) is None

    onboard(sender)
    mark = len(recorder.calls)
    confirm_group(sender)
    assert_no_group_side_effects(calls_after(mark), sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT


def test_allowance_survives_inactivity_reset(monkeypatch: pytest.MonkeyPatch):
    clock = {"now": 1_700_000_000.0}

    def now() -> float:
        return clock["now"]

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr("internal.utils.time", now)

    sender = "79000000051@c.us"
    onboard(sender)
    confirm_group(sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT

    clock["now"] += 301
    onboard(sender)
    mark = len(recorder.calls)
    confirm_group(sender)
    assert_no_group_side_effects(calls_after(mark), sender)
    assert len(create_group_calls()) == PER_SENDER_GROUP_LIMIT


def test_global_cap_resets_after_a_day_and_sender_allowance_does_not(
    monkeypatch: pytest.MonkeyPatch,
):
    clock = {"now": 1_700_000_000.0}

    def now() -> float:
        return clock["now"]

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr("internal.utils.time", now)

    day_one = [f"7900000006{i}@c.us" for i in range(GLOBAL_DAILY_GROUP_CAP)]
    for sender in day_one:
        onboard(sender)
        confirm_group(sender)
    assert len(create_group_calls()) == GLOBAL_DAILY_GROUP_CAP

    extra = "79000000069@c.us"
    mark = len(recorder.calls)
    onboard(extra)
    confirm_group(extra)
    assert_no_group_side_effects(calls_after(mark), extra)

    clock["now"] += DAILY_WINDOW_SECONDS + 1

    next_day = [f"7900000007{i}@c.us" for i in range(GLOBAL_DAILY_GROUP_CAP)]
    for sender in next_day:
        onboard(sender)
        confirm_group(sender)
        assert_group_for(sender, create_group_calls()[-1])
    assert len(create_group_calls()) == GLOBAL_DAILY_GROUP_CAP * 2

    overflow = "79000000079@c.us"
    mark = len(recorder.calls)
    onboard(overflow)
    confirm_group(overflow)
    assert_no_group_side_effects(calls_after(mark), overflow)
    assert len(create_group_calls()) == GLOBAL_DAILY_GROUP_CAP * 2

    mark = len(recorder.calls)
    onboard(day_one[0])
    confirm_group(day_one[0])
    assert_no_group_side_effects(calls_after(mark), day_one[0])
    assert len(create_group_calls()) == GLOBAL_DAILY_GROUP_CAP * 2
