from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Text, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from open_webui.models.chat_messages import ChatMessage
from open_webui.models.chat_task_usage import ChatTaskUsage, cached_input_tokens
from open_webui.models.chats import Chat, wilo_chat_scope
from open_webui.runs import any_active_chat_runs
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.response import normalize_usage, usage_counter


class TokenCounts(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    partial: bool = False

    def add(self, other: 'TokenCounts') -> None:
        for key in ('input_tokens', 'output_tokens', 'total_tokens', 'cached_tokens'):
            value = getattr(other, key)
            if value is not None:
                setattr(self, key, (getattr(self, key) or 0) + value)
        self.partial |= other.partial


class ChatTokenUsageRow(TokenCounts):
    source: Literal['main', 'subagent', 'task']
    model_id: str | None


class ChatTokenUsageResponse(TokenCounts):
    legacy: bool
    rows: list[ChatTokenUsageRow]


def _counts(usage: dict | None, partial: bool = False) -> TokenCounts:
    usage = normalize_usage(usage if isinstance(usage, dict) else {})
    input_tokens = usage.get('input_tokens')
    output_tokens = usage.get('output_tokens')
    total_tokens = usage.get('total_tokens')
    cached_tokens = cached_input_tokens(usage)
    partial = partial or bool(usage.get('incomplete')) or input_tokens is None or output_tokens is None
    if input_tokens is not None and output_tokens is not None and total_tokens != input_tokens + output_tokens:
        # Claude can report uncached input separately from cache reads and writes.
        cache_read = usage_counter(usage.get('cache_read_input_tokens')) or 0
        cache_write = usage_counter(usage.get('cache_creation_input_tokens')) or 0
        if total_tokens == input_tokens + output_tokens + cache_read + cache_write:
            input_tokens += cache_read + cache_write
        else:
            partial = True
    if input_tokens is not None and cached_tokens is not None and cached_tokens > input_tokens:
        cached_tokens = None
        partial = True
    return TokenCounts(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_tokens=cached_tokens,
        partial=partial,
    )


async def get_chat_token_usage(
    chat_id: str, viewer_id: str, db: AsyncSession, *, redis, admin_access: bool
) -> ChatTokenUsageResponse | None:
    if not is_saved_chat_id(chat_id):
        return None
    internal = Chat.meta['internal'].as_boolean()
    owner_chat = (
        await db.execute(
            select(Chat.user_id, Chat.tracks_task_usage).where(
                Chat.id == chat_id, internal.is_not(True), wilo_chat_scope(viewer_id)
            )
        )
    ).one_or_none()
    if not owner_chat or not owner_chat.user_id or (owner_chat.user_id != viewer_id and not admin_access):
        return None

    children = await db.execute(
        select(Chat.id, Chat.tracks_task_usage).where(
            Chat.user_id == owner_chat.user_id,
            internal.is_(True),
            Chat.meta['type'].as_string() == 'subagent',
            Chat.meta['parent_chat_id'].as_string() == chat_id,
        )
    )
    chat_ids = [chat_id]
    legacy = owner_chat.tracks_task_usage is None
    partial = owner_chat.tracks_task_usage is not True
    for child_id, tracks_task_usage in children:
        chat_ids.append(child_id)
        legacy |= tracks_task_usage is None
        partial |= tracks_task_usage is not True

    rows = {}

    def add(source, model_id, usage, partial=False):
        key = (source, model_id)
        if key not in rows:
            rows[key] = ChatTokenUsageRow(source=source, model_id=model_id)
        rows[key].add(_counts(usage, partial))

    # The message row already contains cumulative usage for its tool rounds.
    # Read the failure flag, not the error body.
    failed = func.coalesce(cast(ChatMessage.error, Text), 'null').notin_(['null', '""', '{}', 'false'])
    messages = await db.execute(
        select(ChatMessage.chat_id, ChatMessage.model_id, ChatMessage.usage, ChatMessage.done, failed).where(
            ChatMessage.chat_id.in_(chat_ids),
            ChatMessage.user_id == owner_chat.user_id,
            ChatMessage.role == 'assistant',
        )
    )
    for message_chat_id, model_id, usage, done, failed in messages:
        add('main' if message_chat_id == chat_id else 'subagent', model_id, usage, done is False or failed)

    tasks = await db.execute(
        select(ChatTaskUsage.model_id, ChatTaskUsage.usage).where(ChatTaskUsage.chat_id.in_(chat_ids))
    )
    for model_id, usage in tasks:
        add('task', model_id, usage)

    breakdown = sorted(rows.values(), key=lambda row: (row.source, row.model_id or ''))
    result = ChatTokenUsageResponse(legacy=legacy, partial=partial, rows=breakdown)
    for row in breakdown:
        result.add(row)
    if not result.partial:
        result.partial = await any_active_chat_runs(redis, chat_ids)
    return result
