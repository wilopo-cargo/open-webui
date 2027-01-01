"""One-shot follow-ups in the employee's own Wilo chat. No model or external tools run."""

import asyncio
import logging
from time import time

from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat, Chats, _wilo_chat_id, is_owner_wilo_chat
from open_webui.runs import has_active_runs
from open_webui.utils import wilo
from open_webui.utils.wilo_push import send_native_push
from sqlalchemy import select

log = logging.getLogger(__name__)
_delivering = asyncio.Lock()


def next_reminder(items):
    return min((item['remind_at'] for item in items if not item['done'] and item.get('remind_at')), default=None)


async def deliver_reminders(app):
    from open_webui.utils.automations import _build_request

    if _delivering.locked():
        return
    async with _delivering:
        try:
            due = Chat.meta[('wilo_activity', 'next_reminder_at')].as_integer()
            async with get_async_db() as db:
                users = list(await db.scalars(
                    select(Chat.user_id).where(Chat.wilo_next_brief_at > 0, due <= int(time())).order_by(due).limit(50)
                ))
        except Exception:
            log.warning('Could not load Wilo reminders')
            return
        for user_id in users:
            try:
                await _deliver(_build_request(app), user_id)
            except Exception as error:
                log.warning('Wilo reminder failed: %s', type(error).__name__)


async def _deliver(request, user_id):
    chat_id = _wilo_chat_id(user_id)
    _, model = await wilo._owner_model(request, user_id)
    busy = await has_active_runs(request.app.state.redis, chat_id)
    async with Chats._chat_transaction(chat_id) as (db, chat):
        if not is_owner_wilo_chat(chat, user_id) or (chat.wilo_next_brief_at or 0) <= 0:
            return
        now = int(time())
        activity = dict(chat.meta.get('wilo_activity', {}))
        due = activity.get('next_reminder_at')
        if not due or due > now:
            return  # Another worker delivered it, or the employee changed it.
        if not model or busy or 'wilo_claim_id' in chat.meta or (leaf := await wilo.idle_wilo_leaf(db, chat)) is False:
            # Back off without changing the time shown to the employee. Do not starve the rest of the queue.
            chat.meta = {**chat.meta, 'wilo_activity': {**activity, 'next_reminder_at': now + (60 if model else 3600)}}
            return
        items = []
        lines = []
        for item in activity['items']:
            if not item['done'] and item.get('remind_at') and item['remind_at'] <= now:
                lines.append('- ' + wilo.literal_text(' '.join(item['text'].split())))
                item = {**item, 'remind_at': None, 'reminded_at': now}
            items.append(item)
        activity.update(items=items, next_reminder_at=next_reminder(items))
        chat.meta = {**chat.meta, 'wilo_activity': activity}
        if not lines:
            return
        content = 'Pengingat yang kamu pasang:\n\n' + '\n'.join(lines)
        message_id = await Chats.append_wilo_message(db, chat, leaf, content, now)
    await wilo.reload_wilo_chat(user_id, chat_id, message_id)
    await send_native_push(user_id, f'wilo.reminder:{message_id}', route='activity')
