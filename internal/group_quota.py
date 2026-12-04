from __future__ import annotations

import time
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from whatsapp_chatbot_python.manager.state import AbstractStateManager

PER_SENDER_GROUP_LIMIT = 1
GLOBAL_DAILY_GROUP_CAP = 3
DAILY_WINDOW_SECONDS = 24 * 60 * 60

# Kept outside any sender's entry so that `stop` and the inactivity reset,
# which overwrite sender state, cannot restore a sender's allowance.
# Sender ids are WhatsApp chat ids ("...@c.us"), so this key cannot collide.
GROUP_QUOTA_STORAGE_KEY = "group_creation_quota"

PER_SENDER_KEY = "per_sender"
CREATED_AT_KEY = "created_at"

_quota_lock = Lock()


def reserve_group_creation(state_manager: AbstractStateManager, sender: str) -> bool:
    """
    Atomically consume one group creation for `sender`.

    Returns `True` if the caller may create the group, `False` if the
    sender's allowance or the global daily cap is exhausted.
    """

    with _quota_lock:
        quota = state_manager.get_state_data(GROUP_QUOTA_STORAGE_KEY)
        if quota is None:
            quota = {PER_SENDER_KEY: {}, CREATED_AT_KEY: []}
            state_manager.set_state(GROUP_QUOTA_STORAGE_KEY, None)
            state_manager.set_state_data(GROUP_QUOTA_STORAGE_KEY, quota)

        now = time.time()
        recent = [
            created_at
            for created_at in quota[CREATED_AT_KEY]
            if now - created_at < DAILY_WINDOW_SECONDS
        ]
        quota[CREATED_AT_KEY] = recent

        per_sender = quota[PER_SENDER_KEY]
        used = per_sender.get(sender, 0)
        if used >= PER_SENDER_GROUP_LIMIT or len(recent) >= GLOBAL_DAILY_GROUP_CAP:
            return False

        per_sender[sender] = used + 1
        recent.append(now)
        return True
