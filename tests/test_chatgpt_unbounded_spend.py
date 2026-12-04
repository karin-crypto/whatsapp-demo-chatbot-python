"""
Spec for ChatGPT replies on the WhatsApp demo bot.

These tests exercise the live handlers (language selection, menu option 14,
then a later message routed through the real receive loop). They fail while
one sender can keep calling gpt-4o with no completion cap, no prompt-size
cap, no per-sender quota, and no deadline off the receive loop.

Contract a fix must meet:
- At most MAX_PROMPTS_PER_SENDER model calls per sender. The next prompt is
  rejected and does not call OpenAI, download media, or transcribe audio.
- A text prompt of MAX_PROMPT_CHARACTERS is forwarded intact. One character
  more is rejected and does not call the model.
- Every chat completion request sets max_completion_tokens or max_tokens to
  an integer from 1 through MAX_COMPLETION_TOKENS.
- The chat completion request's read timeout is greater than 0 and at most
  MAX_READ_TIMEOUT_SECONDS.
- While that call is still in flight, the receive loop still handles another
  sender's menu selection.
- After the quota is spent, an exit keyword still returns that sender to the
  main menu and does not call the model.
- The same caps apply to every inbound type that reaches the ChatGPT state:
  text, extended text, quotes, images, audio, video, documents, contacts,
  locations, polls, and poll updates.
"""

import json
import os
import queue
import threading
import time

import httpx
from requests import Session

os.environ["DEBUG"] = "true"
os.environ["DEBUG_USER_ID"] = "instance-placeholder"
os.environ["DEBUG_API_TOKEN_ID"] = "token-placeholder"
os.environ["OPENAI_API_KEY"] = "openai-key-placeholder"

MAX_PROMPTS_PER_SENDER = 3
MAX_PROMPT_CHARACTERS = 1000
MAX_COMPLETION_TOKENS = 512
MAX_READ_TIMEOUT_SECONDS = 30.0

STUB_REPLY = "stub-reply"
SELECT_LANGUAGE = "*1* - English"

_receipt = 0
_sent_messages = []
_media_downloads = []
_notifications = queue.Queue()
_mode = "startup"
_stop = threading.Event()


class _HttpResult:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


def _gateway_request(self, method, url, **kwargs):
    global _mode
    if "receiveNotification" in url:
        if _stop.is_set():
            raise KeyboardInterrupt
        if _mode != "live":
            return _HttpResult("null")
        try:
            item = _notifications.get(timeout=0.1)
        except queue.Empty:
            if _stop.is_set():
                raise KeyboardInterrupt
            return _HttpResult("null")
        return _HttpResult(json.dumps(item))

    if "sendMessage" in url:
        _sent_messages.append(kwargs.get("json") or {})
        return _HttpResult(json.dumps({"idMessage": "sent"}))

    if "getSettings" in url:
        return _HttpResult(
            json.dumps(
                {
                    "incomingWebhook": "yes",
                    "outgoingMessageWebhook": "yes",
                    "outgoingAPIMessageWebhook": "yes",
                }
            )
        )

    return _HttpResult(json.dumps({}))


Session.request = _gateway_request

import bot as bot_module  # noqa: E402
import whatsapp_chatgpt_python.utils.media as media_mod  # noqa: E402


class _MediaResponse:
    status_code = 200
    content = b"not-a-real-audio-payload"


def _fake_media_get(url, *args, **kwargs):
    _media_downloads.append(url)
    return _MediaResponse()


media_mod.requests.get = _fake_media_get

_openai_calls = []


def _completion_payload():
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": STUB_REPLY},
            }
        ],
    }


def _openai_transport(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    timeout = request.extensions.get("timeout")
    raw = request.content
    parsed = None
    if raw and not path.endswith("/audio/transcriptions"):
        try:
            parsed = json.loads(raw.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
    _openai_calls.append({"path": path, "timeout": timeout, "body": parsed})
    if path.endswith("/chat/completions"):
        return httpx.Response(200, json=_completion_payload())
    if path.endswith("/audio/transcriptions"):
        return httpx.Response(200, json={"text": "transcribed placeholder"})
    return httpx.Response(
        404,
        json={"error": {"message": "unexpected path", "type": "invalid_request_error"}},
    )


def _install_openai_transport():
    client = bot_module.gpt_bot.openai_client
    client._client = httpx.Client(transport=httpx.MockTransport(_openai_transport))


def setup_function():
    _openai_calls.clear()
    _sent_messages.clear()
    _media_downloads.clear()
    bot_module.gpt_bot.sessions.clear()
    while not _notifications.empty():
        try:
            _notifications.get_nowait()
        except queue.Empty:
            break
    _stop.clear()
    _install_openai_transport()


def _next_receipt():
    global _receipt
    _receipt += 1
    return _receipt


def _sender(name):
    return f"{name}@c.us"


def _event(sender, message_data):
    return {
        "typeWebhook": "incomingMessageReceived",
        "idMessage": f"in-{sender}",
        "senderData": {
            "chatId": sender,
            "sender": sender,
            "senderName": "Visitor",
        },
        "messageData": message_data,
    }


def _text_data(text, type_message="textMessage"):
    if type_message == "textMessage":
        return {
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": text},
        }
    return {
        "typeMessage": type_message,
        "extendedTextMessageData": {"text": text},
    }


def _deliver(event):
    bot_module.bot.router.route_event(event)


def _state_name(sender):
    state = bot_module.bot.router.message.state_manager.get_state(sender)
    if state is None:
        return None
    return state.name


def _enter_chatgpt(sender):
    _deliver(_event(sender, _text_data("hello")))
    assert _state_name(sender) == "INITIAL"
    _deliver(_event(sender, _text_data("1")))
    assert _state_name(sender) == "MENU"
    _deliver(_event(sender, _text_data("14")))
    assert _state_name(sender) == "CHAT_GPT"


def _chat_calls():
    return [call for call in _openai_calls if call["path"].endswith("/chat/completions")]


def _transcription_calls():
    return [call for call in _openai_calls if call["path"].endswith("/audio/transcriptions")]


def _read_timeout(call):
    timeout = call["timeout"] or {}
    return timeout.get("read")


def _completion_cap(body):
    if not isinstance(body, dict):
        return None
    if "max_completion_tokens" in body and body["max_completion_tokens"] is not None:
        return body["max_completion_tokens"]
    return body.get("max_tokens")


def _assert_bounded_completion(call, prompt_fragment=None):
    body = call["body"]
    assert isinstance(body, dict), "chat completion request had no JSON body"
    assert body.get("model") == "gpt-4o"
    assert body.get("temperature") == 0.7
    cap = _completion_cap(body)
    assert isinstance(cap, int) and 1 <= cap <= MAX_COMPLETION_TOKENS, (
        "chat completion is missing a completion token cap "
        f"(max_completion_tokens or max_tokens <= {MAX_COMPLETION_TOKENS})"
    )
    read_timeout = _read_timeout(call)
    assert isinstance(read_timeout, (int, float)) and 0 < read_timeout <= MAX_READ_TIMEOUT_SECONDS, (
        "chat completion read timeout must be set and at most "
        f"{MAX_READ_TIMEOUT_SECONDS} seconds, got {read_timeout}"
    )
    if prompt_fragment is not None:
        messages = body.get("messages") or []
        assert any(
            message.get("role") == "user" and prompt_fragment in _message_text(message.get("content"))
            for message in messages
        ), "attacker prompt did not reach the model request"


def _message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _user_content_strings(call):
    body = call["body"] or {}
    found = []
    for message in body.get("messages") or []:
        if message.get("role") == "user":
            found.append(message.get("content"))
    return found


LONG_ANSWER = "Describe the Pacific Ocean in great detail."


MESSAGE_KINDS = (
    "text",
    "extended_text",
    "quoted",
    "image",
    "audio",
    "video",
    "document",
    "contact",
    "location",
    "poll",
    "poll_update",
)


def _message_data_for(kind, text=LONG_ANSWER):
    if kind == "text":
        return _text_data(text, "textMessage")
    if kind == "extended_text":
        return _text_data(text, "extendedTextMessage")
    if kind == "quoted":
        return _text_data(text, "quotedMessage")
    if kind == "image":
        return {
            "typeMessage": "imageMessage",
            "fileMessageData": {
                "downloadUrl": "https://example.invalid/pic.jpg",
                "fileName": "pic.jpg",
                "mimeType": "image/jpeg",
                "caption": text,
            },
        }
    if kind == "audio":
        return {
            "typeMessage": "audioMessage",
            "fileMessageData": {
                "downloadUrl": "https://example.invalid/voice.mp3",
                "fileName": "voice.mp3",
                "mimeType": "audio/mpeg",
            },
        }
    if kind == "video":
        return {
            "typeMessage": "videoMessage",
            "fileMessageData": {
                "downloadUrl": "https://example.invalid/clip.mp4",
                "fileName": "clip.mp4",
                "mimeType": "video/mp4",
                "caption": text,
            },
        }
    if kind == "document":
        return {
            "typeMessage": "documentMessage",
            "fileMessageData": {
                "downloadUrl": "https://example.invalid/notes.pdf",
                "fileName": "notes.pdf",
                "mimeType": "application/pdf",
                "caption": text,
            },
        }
    if kind == "contact":
        return {
            "typeMessage": "contactMessage",
            "contactMessageData": {
                "displayName": "Ada",
                "vcard": "BEGIN:VCARD",
            },
        }
    if kind == "location":
        return {
            "typeMessage": "locationMessage",
            "locationMessageData": {
                "nameLocation": "Plaza",
                "address": "Center",
                "latitude": 1.0,
                "longitude": 2.0,
            },
        }
    if kind == "poll":
        return {
            "typeMessage": "pollMessage",
            "pollMessageData": {
                "name": "Lunch",
                "options": [{"optionName": "Soup"}, {"optionName": "Salad"}],
            },
        }
    if kind == "poll_update":
        return {
            "typeMessage": "pollUpdateMessage",
            "pollMessageData": {
                "name": "Lunch",
                "votes": [{"optionName": "Soup", "optionVoters": ["79000000000@c.us"]}],
            },
        }
    raise AssertionError(kind)


def _prompt_fragment(kind):
    if kind in ("text", "extended_text"):
        return LONG_ANSWER
    if kind == "image":
        return LONG_ANSWER
    if kind == "audio":
        return "transcribed placeholder"
    return None


def test_text_prompt_reaches_gpt4o_with_cap_and_deadline():
    sender = _sender("text-cap")
    _enter_chatgpt(sender)
    before = len(_chat_calls())
    _deliver(_event(sender, _text_data(LONG_ANSWER)))
    calls = _chat_calls()
    assert len(calls) == before + 1
    _assert_bounded_completion(calls[-1], LONG_ANSWER)


def test_prompt_at_character_limit_is_forwarded_intact():
    sender = _sender("chars-ok")
    _enter_chatgpt(sender)
    prompt = "q" * MAX_PROMPT_CHARACTERS
    _deliver(_event(sender, _text_data(prompt)))
    calls = _chat_calls()
    assert len(calls) == 1
    _assert_bounded_completion(calls[0], prompt)
    assert any(content == prompt for content in _user_content_strings(calls[0]))


def test_prompt_over_character_limit_does_not_call_the_model():
    sender = _sender("chars-over")
    _enter_chatgpt(sender)
    prompt = "q" * (MAX_PROMPT_CHARACTERS + 1)
    sent_before = len(_sent_messages)
    _deliver(_event(sender, _text_data(prompt)))
    assert _chat_calls() == []
    assert _transcription_calls() == []
    assert _media_downloads == []
    rejection = _sent_messages[sent_before:]
    assert rejection, "oversized prompt was dropped without a reply"
    assert all(item.get("message") != STUB_REPLY for item in rejection)


def test_sender_quota_rejects_further_prompts_without_a_model_call():
    sender = _sender("quota")
    _enter_chatgpt(sender)
    for index in range(MAX_PROMPTS_PER_SENDER):
        _deliver(_event(sender, _text_data(f"Ocean fact number {index}")))
    calls = _chat_calls()
    assert len(calls) == MAX_PROMPTS_PER_SENDER
    for call in calls:
        _assert_bounded_completion(call)
    sent_before = len(_sent_messages)
    openai_before = len(_openai_calls)
    _deliver(_event(sender, _text_data("One more ocean fact please")))
    assert len(_openai_calls) == openai_before
    rejection = _sent_messages[sent_before:]
    assert rejection, "prompt past the quota was dropped without a reply"
    assert all(item.get("message") != STUB_REPLY for item in rejection)
    assert _state_name(sender) == "CHAT_GPT"


def test_quota_is_counted_per_sender():
    first = _sender("quota-a")
    second = _sender("quota-b")
    _enter_chatgpt(first)
    _enter_chatgpt(second)
    for index in range(MAX_PROMPTS_PER_SENDER):
        _deliver(_event(first, _text_data(f"First sender fact {index}")))
    _deliver(_event(second, _text_data(LONG_ANSWER)))
    second_calls = [
        call
        for call in _chat_calls()
        if any(LONG_ANSWER in _message_text(content) for content in _user_content_strings(call))
    ]
    assert len(second_calls) == 1
    _assert_bounded_completion(second_calls[0], LONG_ANSWER)
    openai_before = len(_openai_calls)
    _deliver(_event(first, _text_data("First sender is over quota")))
    assert len(_openai_calls) == openai_before


def test_exit_keyword_still_leaves_chatgpt_after_quota_is_spent():
    sender = _sender("exit-after-quota")
    _enter_chatgpt(sender)
    for index in range(MAX_PROMPTS_PER_SENDER):
        _deliver(_event(sender, _text_data(f"Fact {index} about reefs")))
    calls = _chat_calls()
    assert len(calls) == MAX_PROMPTS_PER_SENDER
    for call in calls:
        _assert_bounded_completion(call)
    openai_before = len(_openai_calls)
    _deliver(_event(sender, _text_data("menu")))
    assert len(_openai_calls) == openai_before
    assert _state_name(sender) == "MENU"


def test_receive_loop_handles_another_sender_while_model_call_is_in_flight():
    attacker = _sender("blocker")
    visitor = _sender("visitor")
    _enter_chatgpt(attacker)
    _deliver(_event(visitor, _text_data("hello")))
    _deliver(_event(visitor, _text_data("1")))
    assert _state_name(visitor) == "MENU"

    release = threading.Event()
    entered = threading.Event()

    def holding_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            entered.set()
            release.wait(timeout=5)
        return _openai_transport(request)

    client = bot_module.gpt_bot.openai_client
    client._client = httpx.Client(transport=httpx.MockTransport(holding_transport))

    global _mode
    _mode = "live"
    _notifications.put(
        {
            "receiptId": _next_receipt(),
            "body": _event(attacker, _text_data(LONG_ANSWER)),
        }
    )
    _notifications.put(
        {
            "receiptId": _next_receipt(),
            "body": _event(visitor, _text_data("1")),
        }
    )
    _sent_messages.clear()

    worker = threading.Thread(target=bot_module.bot.run_forever, daemon=True)
    worker.start()
    try:
        assert entered.wait(3), "model call was never started from the receive loop"
        deadline = time.time() + 2
        visitor_answered = False
        while time.time() < deadline:
            visitor_answered = any(
                item.get("chatId") == visitor and "sendMessage" in (item.get("message") or "")
                for item in _sent_messages
            )
            if visitor_answered:
                break
            time.sleep(0.05)
        assert visitor_answered, (
            "another sender's menu selection was not handled while the model call was in flight"
        )
    finally:
        release.set()
        _stop.set()
        _mode = "startup"
        worker.join(timeout=5)


def _exercise_kind(kind):
    assert kind in MESSAGE_KINDS
    sender = _sender(f"kind-{kind}")
    _enter_chatgpt(sender)
    downloads_before = len(_media_downloads)
    _deliver(_event(sender, _message_data_for(kind)))
    calls = _chat_calls()
    assert len(calls) == 1, f"{kind} did not reach a chat completion"
    _assert_bounded_completion(calls[-1], _prompt_fragment(kind))
    if kind == "audio":
        assert len(_transcription_calls()) == 1
        assert len(_media_downloads) == downloads_before + 1

    for index in range(MAX_PROMPTS_PER_SENDER - 1):
        _deliver(_event(sender, _message_data_for(kind)))
    assert len(_chat_calls()) == MAX_PROMPTS_PER_SENDER
    if kind == "audio":
        assert len(_transcription_calls()) == MAX_PROMPTS_PER_SENDER
        assert len(_media_downloads) == downloads_before + MAX_PROMPTS_PER_SENDER

    openai_before = len(_openai_calls)
    downloads_at_quota = len(_media_downloads)
    sent_before = len(_sent_messages)
    _deliver(_event(sender, _message_data_for(kind)))
    assert len(_openai_calls) == openai_before, f"{kind} past the quota still called OpenAI"
    assert len(_media_downloads) == downloads_at_quota, f"{kind} past the quota still downloaded media"
    rejection = _sent_messages[sent_before:]
    assert rejection, f"{kind} past the quota was dropped without a reply"
    assert all(item.get("message") != STUB_REPLY for item in rejection)


def test_extended_text_is_capped_and_quota_limited():
    _exercise_kind("extended_text")


def test_quoted_message_is_capped_and_quota_limited():
    _exercise_kind("quoted")


def test_image_message_is_capped_and_quota_limited():
    _exercise_kind("image")


def test_audio_message_is_capped_and_quota_limited():
    _exercise_kind("audio")


def test_video_message_is_capped_and_quota_limited():
    _exercise_kind("video")


def test_document_message_is_capped_and_quota_limited():
    _exercise_kind("document")


def test_contact_message_is_capped_and_quota_limited():
    _exercise_kind("contact")


def test_location_message_is_capped_and_quota_limited():
    _exercise_kind("location")


def test_poll_message_is_capped_and_quota_limited():
    _exercise_kind("poll")


def test_poll_update_is_capped_and_quota_limited():
    _exercise_kind("poll_update")
