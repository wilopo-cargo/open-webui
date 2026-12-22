"""Hold Wilo posts while a realtime call owns a chat lease."""

from time import time
from typing import Literal

from open_webui.models.chats import Chats, is_owner_wilo_chat

_CALL_LEASES = 'wilo_calls'
# Allow two missed one-minute auth heartbeats before another worker can post.
_CALL_LEASE_SECONDS = 180


def wilo_call_active(chat) -> bool:
    """Check the chat row already locked by the posting transaction."""
    if not chat or not (leases := (chat.meta or {}).get(_CALL_LEASES)) or not is_owner_wilo_chat(chat, chat.user_id):
        return False
    now = time()
    return any(expires_at > now for expires_at in leases.values())


async def update_wilo_call(chat_id: str, user_id: str, call_id: str, action: Literal['start', 'refresh', 'end']) -> bool:
    async with Chats._chat_transaction(chat_id) as (_, chat):
        if not is_owner_wilo_chat(chat, user_id):
            return False
        meta = dict(chat.meta)
        now = time()
        leases = {key: expiry for key, expiry in meta.get(_CALL_LEASES, {}).items() if expiry > now}
        if action == 'refresh' and call_id not in leases:
            return False
        if action == 'end':
            leases.pop(call_id, None)
        else:
            leases[call_id] = now + _CALL_LEASE_SECONDS
        if leases:
            meta[_CALL_LEASES] = leases
        else:
            meta.pop(_CALL_LEASES, None)
        chat.meta = meta
        return True
