"""Background model calls have no chat_message row of their own."""

import logging

from open_webui.internal.db import Base, get_async_db_context
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.response import normalize_usage, usage_counter
from sqlalchemy import JSON, Column, ForeignKey, Integer, Text, insert, literal, select, update
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)


class ChatTaskUsage(Base):
    __tablename__ = 'chat_task_usage'

    id = Column(Integer, primary_key=True)
    chat_id = Column(Text, ForeignKey('chat.id', ondelete='CASCADE'), nullable=False, index=True)
    model_id = Column(Text, nullable=True)
    task = Column(Text, nullable=False)
    usage = Column(JSON, nullable=True)


def cached_input_tokens(usage: dict) -> int | None:
    cached = usage_counter(usage.get('cache_read_input_tokens'))
    for key in ('input_tokens_details', 'prompt_tokens_details'):
        details = usage.get(key)
        if cached is None and isinstance(details, dict):
            cached = usage_counter(details.get('cached_tokens'))
    return cached if cached is not None else usage_counter(usage.get('cache_n'))


async def record_chat_task_usage(
    chat_id: str, user_id: str, model_id: str | None, task: str, usage: dict | None
) -> None:
    from open_webui.models.chats import Chat

    if not isinstance(chat_id, str) or not is_saved_chat_id(chat_id) or not user_id:
        return

    measured = normalize_usage(usage or {})
    counters = {key: measured[key] for key in ('input_tokens', 'output_tokens', 'total_tokens') if key in measured}
    if (cached := cached_input_tokens(measured)) is not None:
        counters['cache_read_input_tokens'] = cached
    if (created := usage_counter(measured.get('cache_creation_input_tokens'))) is not None:
        counters['cache_creation_input_tokens'] = created
    if measured.get('incomplete'):
        counters['incomplete'] = True

    # A task endpoint can receive a client-supplied chat ID. Check ownership in the insert itself.
    owned = (Chat.id == chat_id) & (Chat.user_id == user_id)
    statement = insert(ChatTaskUsage).from_select(
        ['chat_id', 'model_id', 'task', 'usage'],
        select(Chat.id, literal(model_id, Text), literal(task, Text), literal(counters or None, JSON)).where(owned),
    )
    try:
        async with get_async_db_context() as db:
            await db.execute(statement)
            await db.commit()
    except SQLAlchemyError:
        # Never retry the insert after an ambiguous commit or fail the model response.
        log.warning('Could not record chat task usage', exc_info=True)
        try:
            async with get_async_db_context() as db:
                await db.execute(update(Chat).where(owned, Chat.tracks_task_usage.is_(True)).values(tracks_task_usage=False))
                await db.commit()
        except SQLAlchemyError:
            log.warning('Could not mark chat usage as partial', exc_info=True)
