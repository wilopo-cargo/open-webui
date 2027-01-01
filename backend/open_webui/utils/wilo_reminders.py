"""One-shot follow-ups in the employee's own Wilo chat. No model or external tools run."""

import asyncio
import logging
from time import time
from uuid import uuid4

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


class ActivityError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _own_activity(chat, user_id):
    if not is_owner_wilo_chat(chat, user_id):
        raise ActivityError(404, 'Tindak lanjut tidak ditemukan.')
    if chat.wilo_next_brief_at is None:
        raise ActivityError(409, 'Mulai Wilo dulu untuk membuat tindak lanjut.')
    return chat.meta.get('wilo_activity', {})


def _check_time(remind_at, now):
    if remind_at is not None and remind_at <= now:
        raise ActivityError(422, 'Waktunya sudah lewat. Pilih waktu yang belum lewat.')


def _existing_follow_up(items, text, remind_at):
    for item in items:
        if not item['done'] and item['text'].casefold() == text.casefold():
            if remind_at is not None and item.get('remind_at') != remind_at:
                raise ActivityError(409, 'Tindak lanjut ini sudah ada. Ubah pengingatnya di Aktivitas.')
            return item
    return None


def _check_limit(open_count):
    if open_count > 10:
        raise ActivityError(409, 'Selesaikan satu tindak lanjut dulu. Maksimal 10 yang terbuka.')


def mutate_follow_ups(chat, user_id, change, *, now):
    """Apply a validated change under the caller's chat lock. Return the item and whether it changed."""
    activity = dict(_own_activity(chat, user_id))
    items = list(activity.get('items', []))
    remind_at = change.get('remind_at')
    _check_time(remind_at, now)
    if 'text' in change:
        text = change['text']
        if item := _existing_follow_up(items, text, remind_at):
            return item, False
        item = {'id': str(uuid4()), 'text': text, 'done': False, 'created_at': now}
        if remind_at is not None:
            item['remind_at'] = remind_at
        items.append(item)
    else:
        target = change.get('remove', change.get('id'))
        index = next((i for i, item in enumerate(items) if item['id'] == target), None)
        if index is None:
            raise ActivityError(404, 'Tindak lanjut tidak ditemukan.')
        item = items[index]
        if 'remind_at' in change:
            if item['done']:
                raise ActivityError(409, 'Tindak lanjut ini sudah selesai.')
            item = {**item, 'remind_at': remind_at}
            item.pop('reminded_at', None)
            items[index] = item
        elif 'done' in change:
            if item['done'] == change['done']:
                return item, False
            item = {**items.pop(index), 'done': change['done']}
            if item['done']:
                item.pop('remind_at', None)
                item['done_at'] = now
            else:
                item.pop('done_at', None)
            items.append(item)
        else:
            items.pop(index)
            if 'evidence_key' in item:
                activity['dismissed'] = [*activity.get('dismissed', [])[-99:], item['evidence_key']]
    opened = [item for item in items if not item['done']]
    _check_limit(len(opened))
    activity.update(items=opened + [item for item in items if item['done']][-10:], next_reminder_at=next_reminder(opened))
    chat.meta = {**chat.meta, 'wilo_activity': activity}
    return item, True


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
    user, model = await wilo._owner_model(request, user_id)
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
        from open_webui.utils.wilo_daily import visible_follow_ups

        visible = await visible_follow_ups(user, model, chat, activity['items'])
        visible_ids = {item['id'] for item in visible}
        items = []
        lines = []
        reminder_id = None
        for item in activity['items']:
            if item['id'] not in visible_ids:
                items.append(item)
                continue
            if not item['done'] and item.get('remind_at') and item['remind_at'] <= now:
                reminder_id = item['id']
                lines.append('- ' + wilo.literal_text(' '.join(item['text'].split())))
                item = {**item, 'remind_at': None, 'reminded_at': now}
            items.append(item)
        activity.update(
            items=items,
            next_reminder_at=next_reminder(item for item in items if item['id'] in visible_ids),
        )
        chat.meta = {**chat.meta, 'wilo_activity': activity}
        if not lines:
            return
        content = 'Pengingat yang kamu pasang:\n\n' + '\n'.join(lines)
        message_id = await Chats.append_wilo_message(db, chat, leaf, content, now)
    await wilo.reload_wilo_chat(user_id, chat_id, message_id)
    if len(lines) == 1:
        target = {'kind': 'reminder', 'id': reminder_id}
        route = 'activity'
    else:
        target = {'kind': 'message', 'id': message_id}
        route = 'chat'
    await send_native_push(user_id, f'wilo.reminder:{message_id}', route=route, target=target)
