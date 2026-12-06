"""Group-creation failures must not stall the demo bot's notification loop.

These tests exercise the shipped handler
(``group_creation_1_option_handler``) and the avatar handler, which shares
the same uncaught non-KeyError on a provider response. They run the real
``GreenAPIBot.run_forever`` loop from whatsapp-chatbot-python 0.9.9 and the
real HTTP client from whatsapp-api-client-python 0.0.53 against a local
stand-in of the provider queue.

The stand-in follows the provider's documented queue: ReceiveNotification
returns the oldest notification still in the queue, and that notification
stays there until DeleteNotification. An empty queue is a JSON null, which
is what the library treats as "nothing to route".

The tests fail while a rejected create, a false ``created`` flag, or a
rejected group picture (and the same pattern on getAvatar) escapes the
handler. They pass once that failure is reported to the sender and the
loop moves on to the next chat.

Run from the repository root:

    python -m unittest tests.test_group_creation_queue_dos -v
"""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import urlparse

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

ATTACKER = "79001111111@c.us"
LATER_SENDER = "79002222222@c.us"
INSTANCE_WID = "79000000000@c.us"
INSTANCE_ID = "1000000001"
API_TOKEN = "placeholder-token"

# Modes for the create / picture / avatar endpoints.
MODE_HTTP_500 = "http_500"
MODE_CREATED_FALSE = "created_false"
MODE_PICTURE_HTTP_500 = "picture_http_500"
MODE_SUCCESS = "success"
MODE_AVATAR_HTTP_500 = "avatar_http_500"


class ProviderState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.queue: list[dict[str, Any]] = []
        self.next_receipt = 1
        self.mode = MODE_HTTP_500
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.receive_log: list[tuple[float, Optional[int]]] = []
        self.deleted: list[int] = []

    def reset(self, mode: str) -> None:
        with self.lock:
            self.queue.clear()
            self.mode = mode
            self.events.clear()
            self.receive_log.clear()
            self.deleted.clear()

    def enqueue(self, sender: str, text: str) -> int:
        with self.lock:
            receipt_id = self.next_receipt
            self.next_receipt += 1
            self.queue.append(
                {
                    "receiptId": receipt_id,
                    "body": {
                        "typeWebhook": "incomingMessageReceived",
                        "instanceData": {
                            "idInstance": int(INSTANCE_ID),
                            "wid": INSTANCE_WID,
                            "typeInstance": "whatsapp",
                        },
                        "timestamp": 1700000000,
                        "idMessage": f"MSG{receipt_id}",
                        "senderData": {
                            "chatId": sender,
                            "sender": sender,
                            "senderName": "Demo Sender",
                            "senderContactName": "Demo Sender",
                        },
                        "messageData": {
                            "typeMessage": "textMessage",
                            "textMessageData": {"textMessage": text},
                        },
                    },
                }
            )
            return receipt_id

    def peek(self) -> Optional[dict[str, Any]]:
        with self.lock:
            if not self.queue:
                self.receive_log.append((time.monotonic(), None))
                return None
            item = self.queue[0]
            self.receive_log.append((time.monotonic(), item["receiptId"]))
            return item

    def delete(self, receipt_id: int) -> None:
        with self.lock:
            self.deleted.append(receipt_id)
            self.queue = [
                item for item in self.queue if item["receiptId"] != receipt_id
            ]

    def record(self, kind: str, payload: dict[str, Any]) -> None:
        with self.lock:
            self.events.append((kind, payload))

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "mode": self.mode,
                "events": list(self.events),
                "receive_log": list(self.receive_log),
                "deleted": list(self.deleted),
                "queued": [item["receiptId"] for item in self.queue],
            }


PROVIDER = ProviderState()


class ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        content_type = self.headers.get("Content-Type", "")
        if "application/json" not in content_type:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _send(self, status: int, payload: Any) -> None:
        if payload is None:
            raw = b"null"
        else:
            raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path.endswith(f"/receiveNotification/{API_TOKEN}"):
            item = PROVIDER.peek()
            self._send(200, item)
            return
        if "/getSettings/" in path:
            self._send(
                200,
                {
                    "wid": INSTANCE_WID,
                    "incomingWebhook": "yes",
                    "outgoingMessageWebhook": "no",
                    "outgoingAPIMessageWebhook": "no",
                },
            )
            return
        self._send(200, {})

    def do_DELETE(self) -> None:  # noqa: N802
        self._read_body()
        path = urlparse(self.path).path
        receipt_id = int(path.rstrip("/").rsplit("/", 1)[-1])
        PROVIDER.delete(receipt_id)
        self._send(200, {"result": True})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if "/createGroup/" in path:
            body = self._json_body()
            PROVIDER.record("createGroup", body)
            mode = PROVIDER.snapshot()["mode"]
            if mode in (MODE_HTTP_500, MODE_AVATAR_HTTP_500):
                self._send(500, {"message": "rate overlimit"})
                return
            if mode == MODE_CREATED_FALSE:
                self._send(200, {"created": False})
                return
            self._send(
                200,
                {
                    "created": True,
                    "chatId": "120363000000000000@g.us",
                    "groupInviteLink": "https://chat.whatsapp.com/InvitePlaceholder",
                },
            )
            return

        if "/setGroupPicture/" in path:
            self._read_body()
            PROVIDER.record("setGroupPicture", {})
            mode = PROVIDER.snapshot()["mode"]
            if mode == MODE_PICTURE_HTTP_500:
                self._send(500, {"message": "picture rejected"})
                return
            self._send(200, {"setGroupPicture": True, "urlAvatar": ""})
            return

        if "/getAvatar/" in path:
            body = self._json_body()
            PROVIDER.record("getAvatar", body)
            mode = PROVIDER.snapshot()["mode"]
            if mode == MODE_AVATAR_HTTP_500:
                self._send(500, {"message": "avatar unavailable"})
                return
            self._send(200, {"urlAvatar": "", "available": False})
            return

        if "/sendMessage/" in path:
            body = self._json_body()
            PROVIDER.record("sendMessage", body)
            self._send(200, {"idMessage": "outbound"})
            return

        self._read_body()
        PROVIDER.record(path.rsplit("/", 2)[-2], {})
        self._send(200, {"idMessage": "ok"})


class GroupCreationQueueTests(unittest.TestCase):
    server: ThreadingHTTPServer
    demo: Any
    stop_event: threading.Event
    runner: Optional[threading.Thread]

    @classmethod
    def setUpClass(cls) -> None:
        os.chdir(REPO_ROOT)
        os.environ["DEBUG_USER_ID"] = INSTANCE_ID
        os.environ["DEBUG_API_TOKEN_ID"] = API_TOKEN
        os.environ["NO_PROXY"] = "*"
        os.environ["no_proxy"] = "*"

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)
        cls.server.daemon_threads = True
        port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

        import whatsapp_chatbot_python.bot as chatbot_bot

        original_green = chatbot_bot.GreenAPI

        def green_api_on_local_provider(*args: Any, **kwargs: Any) -> Any:
            kwargs["host"] = base
            kwargs["media"] = base
            return original_green(*args, **kwargs)

        chatbot_bot.GreenAPI = green_api_on_local_provider

        import bot as demo

        cls.demo = demo
        cls.stop_event = threading.Event()
        receiving = demo.bot.api.receiving
        original_receive = receiving.receiveNotification

        def receive_until_stopped() -> Any:
            if cls.stop_event.is_set():
                raise KeyboardInterrupt
            return original_receive()

        receiving.receiveNotification = receive_until_stopped
        cls.runner = None

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stop_event.set()
        if cls.runner is not None:
            cls.runner.join(timeout=3)
        cls.server.shutdown()

    def setUp(self) -> None:
        self.stop_event.clear()
        self.demo.bot.router.message.state_manager.storage.clear()
        self.runner = None

    def tearDown(self) -> None:
        self.stop_event.set()
        if self.runner is not None:
            self.runner.join(timeout=3)

    def _start_loop(self) -> None:
        def run() -> None:
            self.demo.bot.run_forever()

        self.runner = threading.Thread(target=run, daemon=True)
        self.runner.start()

    def _wait(self, predicate: Callable[[], bool], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)

    def _play(self, steps: list[tuple[str, str]], mode: str) -> dict[int, str]:
        PROVIDER.reset(mode)
        receipts: dict[int, str] = {}
        for sender, text in steps:
            receipt_id = PROVIDER.enqueue(sender, text)
            receipts[receipt_id] = sender
        self._start_loop()
        return receipts

    def _confirm_flow(self) -> list[tuple[str, str]]:
        return [
            (ATTACKER, "hello"),
            (ATTACKER, "1"),
            (ATTACKER, "11"),
            (ATTACKER, "1"),
            (LATER_SENDER, "hello"),
        ]

    def _receive_times(self, receipt_id: int) -> list[float]:
        return [
            stamp
            for stamp, seen in PROVIDER.snapshot()["receive_log"]
            if seen == receipt_id
        ]

    def _events(self, kind: str) -> list[dict[str, Any]]:
        return [payload for name, payload in PROVIDER.snapshot()["events"] if name == kind]

    def _assert_later_sender_served(self) -> None:
        messages = [
            payload.get("message", "")
            for payload in self._events("sendMessage")
            if payload.get("chatId") == LATER_SENDER
        ]
        self.assertTrue(
            any("English" in message for message in messages),
            "A later sender was not served. "
            f"queue={PROVIDER.snapshot()['queued']} "
            f"deleted={PROVIDER.snapshot()['deleted']} "
            f"messages={messages}",
        )

    def _assert_receipt_once(self, receipt_id: int) -> None:
        times = self._receive_times(receipt_id)
        gap = None
        if len(times) >= 2:
            gap = round(times[1] - times[0], 3)
        self.assertEqual(
            len(times),
            1,
            "The same notification was received again instead of being "
            f"finished. deliveries={len(times)} gap_seconds={gap} "
            f"deleted={PROVIDER.snapshot()['deleted']}",
        )
        self.assertIn(receipt_id, PROVIDER.snapshot()["deleted"])

    def _messages_after(self, kind: str, chat_id: str) -> list[str]:
        seen_marker = False
        messages: list[str] = []
        for name, payload in PROVIDER.snapshot()["events"]:
            if name == kind:
                seen_marker = True
                continue
            if (
                seen_marker
                and name == "sendMessage"
                and payload.get("chatId") == chat_id
            ):
                messages.append(payload.get("message", ""))
        return messages

    def _assert_sender_told_group_not_created(self) -> None:
        messages = self._messages_after("createGroup", ATTACKER)
        self.assertTrue(
            any(_states_creation_failed(message) for message in messages),
            "The sender was not told that the group was not created. "
            f"messages_after_create={messages}",
        )

    def test_http_500_on_create_does_not_block_later_sender(self) -> None:
        receipts = self._play(self._confirm_flow(), MODE_HTTP_500)
        confirm = _receipt_for(receipts, ATTACKER, index=3)

        def settled() -> bool:
            times = self._receive_times(confirm)
            later = any(
                payload.get("chatId") == LATER_SENDER
                for payload in self._events("sendMessage")
            )
            return len(times) >= 2 or (later and confirm in PROVIDER.snapshot()["deleted"])

        self._wait(settled, timeout=12)
        self.stop_event.set()
        assert self.runner is not None
        self.runner.join(timeout=3)

        creates = self._events("createGroup")
        self.assertGreaterEqual(len(creates), 1)
        self.assertIn(ATTACKER, creates[0].get("chatIds", []))
        self.assertEqual(
            len(creates),
            1,
            "createGroup ran again for the same notification: "
            f"{len(creates)} calls",
        )
        self._assert_receipt_once(confirm)
        self._assert_sender_told_group_not_created()
        self._assert_later_sender_served()

    def test_created_false_does_not_block_later_sender(self) -> None:
        receipts = self._play(self._confirm_flow(), MODE_CREATED_FALSE)
        confirm = _receipt_for(receipts, ATTACKER, index=3)

        def settled() -> bool:
            times = self._receive_times(confirm)
            later = any(
                payload.get("chatId") == LATER_SENDER
                for payload in self._events("sendMessage")
            )
            return len(times) >= 2 or (later and confirm in PROVIDER.snapshot()["deleted"])

        self._wait(settled, timeout=12)
        self.stop_event.set()
        assert self.runner is not None
        self.runner.join(timeout=3)

        self.assertEqual(len(self._events("createGroup")), 1)
        self._assert_receipt_once(confirm)
        self._assert_sender_told_group_not_created()
        self._assert_later_sender_served()

    def test_picture_http_500_does_not_block_later_sender(self) -> None:
        receipts = self._play(self._confirm_flow(), MODE_PICTURE_HTTP_500)
        confirm = _receipt_for(receipts, ATTACKER, index=3)

        def settled() -> bool:
            times = self._receive_times(confirm)
            later = any(
                payload.get("chatId") == LATER_SENDER
                for payload in self._events("sendMessage")
            )
            return len(times) >= 2 or (later and confirm in PROVIDER.snapshot()["deleted"])

        self._wait(settled, timeout=12)
        self.stop_event.set()
        assert self.runner is not None
        self.runner.join(timeout=3)

        self.assertEqual(len(self._events("createGroup")), 1)
        self.assertEqual(len(self._events("setGroupPicture")), 1)
        replies = self._messages_after("setGroupPicture", ATTACKER)
        self.assertTrue(
            any(message.strip() for message in replies),
            "The sender got no reply after the group picture was rejected. "
            f"messages_after_picture={replies}",
        )
        self._assert_receipt_once(confirm)
        self._assert_later_sender_served()

    def test_avatar_http_500_does_not_block_later_sender(self) -> None:
        receipts = self._play(
            [
                (ATTACKER, "hello"),
                (ATTACKER, "1"),
                (ATTACKER, "9"),
                (LATER_SENDER, "hello"),
            ],
            MODE_AVATAR_HTTP_500,
        )
        avatar_receipt = _receipt_for(receipts, ATTACKER, index=2)

        def settled() -> bool:
            times = self._receive_times(avatar_receipt)
            later = any(
                payload.get("chatId") == LATER_SENDER
                for payload in self._events("sendMessage")
            )
            return len(times) >= 2 or (
                later and avatar_receipt in PROVIDER.snapshot()["deleted"]
            )

        self._wait(settled, timeout=12)
        self.stop_event.set()
        assert self.runner is not None
        self.runner.join(timeout=3)

        self.assertEqual(len(self._events("getAvatar")), 1)
        self._assert_receipt_once(avatar_receipt)
        self._assert_later_sender_served()

    def test_successful_group_creation_reaches_later_sender(self) -> None:
        receipts = self._play(self._confirm_flow(), MODE_SUCCESS)
        confirm = _receipt_for(receipts, ATTACKER, index=3)

        def settled() -> bool:
            later = any(
                payload.get("chatId") == LATER_SENDER
                for payload in self._events("sendMessage")
            )
            return later and confirm in PROVIDER.snapshot()["deleted"]

        self._wait(settled, timeout=8)
        self.stop_event.set()
        assert self.runner is not None
        self.runner.join(timeout=3)

        self.assertEqual(len(self._events("createGroup")), 1)
        self.assertEqual(len(self._events("setGroupPicture")), 1)
        replies = self._messages_after("createGroup", ATTACKER)
        self.assertTrue(
            any("chat.whatsapp.com/InvitePlaceholder" in message for message in replies),
            f"Successful create did not return the invite link. messages={replies}",
        )
        self._assert_receipt_once(confirm)
        self._assert_later_sender_served()


def _receipt_for(receipts: dict[int, str], sender: str, index: int) -> int:
    matches = [receipt for receipt, owner in receipts.items() if owner == sender]
    return matches[index]


def _states_creation_failed(message: str) -> bool:
    lowered = message.lower()
    if "chat.whatsapp.com" in lowered or "successfully" in lowered:
        return False
    needles = (
        "not creat",
        "cannot creat",
        "can't creat",
        "unable to creat",
        "failed to creat",
        "could not creat",
        "wasn't creat",
        "was not creat",
    )
    return any(needle in lowered for needle in needles)


if __name__ == "__main__":
    unittest.main()
