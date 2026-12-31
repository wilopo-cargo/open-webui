"""Longer jobs in a thread of their own, so Wilo's chat stays short.

A thread is a private chat that Wilo starts from its own. It runs as Wilo and can only look things up. When it is done,
the app posts the start of its answer in Wilo's chat as Wilo's reply. Archiving a thread closes it.
"""

import asyncio
import logging
import re
from datetime import datetime
from itertools import dropwhile, takewhile
from time import time
from uuid import uuid4

from fastapi import Request
from sqlalchemy import select

from open_webui.internal.db import get_async_db
from open_webui.models.chat_messages import ChatMessage, ChatMessages
from open_webui.models.chats import (
    Chat,
    ChatForm,
    Chats,
    WILO_MODEL_ID,
    _wilo_chat_id,
    is_owner_wilo_chat,
    is_wilo_thread,
)
from open_webui.models.config import Config
from open_webui.models.users import UserModel
from open_webui.runs import has_active_runs
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import get_output_text
from open_webui.utils.session_records import has_pending_tool_approval
from open_webui.utils.wilo import WIB, idle_wilo_leaf, literal_text, reload_wilo_chat
from open_webui.utils.wilo_knowledge import is_policy_answer
from open_webui.utils.wilo_push import send_native_push

log = logging.getLogger(__name__)

THREADS_KEY = 'wilo.threads'
_AT_ONCE = 3  # Working threads for one person. Everyone shares the model's quota.
_LISTED = 15
_TITLE_CHARS = 60
_REPLY_CHARS = 1000
_STARTING_SECONDS = 60  # Between saving a reply and its run. Without a run after that, the server stopped.
_LOOK_SECONDS = 2
_FOLLOW_SECONDS = 3 * 3600  # Someone can be on a call with Wilo, or leave a question in its chat open.
_BELOW = re.compile(r'\s*(#{1,6} |\||```|-{3,}\s*$)')  # Where the details of an answer start.
_following: dict[tuple[str, str], asyncio.Task] = {}
# The app's own tools that only look something up. Of the connected servers, a thread gets what they mark as read-only.
_LOOKUPS = {
    'get_current_timestamp', 'search_web', 'fetch_url', 'search_chats', 'view_chat', 'search_memories', 'list_memories',
    'list_memory_paths', 'read_memory_path', 'list_knowledge', 'search_knowledge_bases', 'query_knowledge_bases',
    'search_knowledge_files', 'grep_knowledge_files', 'query_knowledge_files', 'view_file', 'list_chat_files',
    'query_chat_files', 'grep_chat_files', 'view_skill', 'read_skill_file', 'grep_skill_files',
}
THREAD_PROMPT = """# This chat is a thread

Wilo's own chat handed a job over to this thread, so that chat stays short. You can't see that chat. What it asks for arrives here as `<message … title="Wilo">`. Do the whole job here.

You can only look things up here. Nothing in V3, email or another app can be changed or sent from a thread, and you can't make files. Prepare the text or the values instead.

When the employee writes here themselves, simply answer them. If they ask for a change, say that you can do it when they ask in Wilo's own chat.

## Your final answer to a message from Wilo's own chat

1. **The reply** comes first. The app posts only this part in Wilo's own chat, as your next message there, and many employees read nothing else. Give the result itself and make clear what it is about, in one to three short sentences. For a list or a ranking, add the top five as bullets. Say what you found, not how you checked it, and don't mention this thread or the other chat. If the job needs something that only the employee knows, do what you can first and close the reply with that question. If it needs a change, close with an offer to make it, such as “Mau aku tutup task itu?”. You can do that there once they say yes.
2. **The details** follow under a heading: the full table, the draft, the sources and the limits. Leave them out when the reply says it all. The app cuts the answer at the first heading, table or code block, so don't ask anything below it."""


async def threads_on(user_id: str) -> bool:
    """Whether this person's longer jobs go to a thread. While it is tested, only for the testers."""
    setting = await Config.get(THREADS_KEY) or {}
    return setting.get('mode') == 'on' or setting.get('mode') == 'shadow' and user_id in setting.get('testers', ())


def only_reads(tools: dict[str, dict]) -> dict[str, dict]:
    """What a thread may use of the tools a chat gets. Whatever does not say that it only reads stays out."""

    def reads(tool: dict) -> bool:
        if tool.get('type') == 'mcp':
            definition = tool['client'].tool_definitions.get(tool['mcp_tool_name']) or {}
            return (definition.get('annotations') or {}).get('readOnlyHint') is True
        return tool.get('type') == 'builtin' and tool['tool_id'].removeprefix('builtin:') in _LOOKUPS

    return {name: tool for name, tool in tools.items() if reads(tool)}


async def _threads(user_id: str, limit: int | None = None) -> list:
    """This person's threads that are not archived, the last used first. Finished ones can be continued too."""
    async with get_async_db() as db:
        return list(await db.execute(
            select(Chat.id, Chat.title, Chat.updated_at, Chat.current_message_id)
            .where(*_private_thread_scope(user_id))
            .order_by(Chat.updated_at.desc(), Chat.id)
            .limit(limit)
        ))


def _private_thread_scope(user_id: str):
    return (
        Chat.user_id == user_id,
        Chat.meta['wilo_thread'].as_boolean().is_(True),
        Chat.meta['wilo_private'].as_boolean().is_(True),
        Chat.meta['parent_chat_id'].as_string() == _wilo_chat_id(user_id),
        Chat.archived.is_not(True),
    )


async def recent_threads(redis, user_id: str) -> list[dict]:
    """Current replies, not the first job's result. Never load earlier turns or the parent chat."""
    async with get_async_db() as db:
        rows = (await db.execute(
            select(
                Chat.id, Chat.title, Chat.updated_at, ChatMessage.role, ChatMessage.done,
                ChatMessage.error, ChatMessage.content, ChatMessage.output, ChatMessage.sources,
            )
            .outerjoin(ChatMessage, (ChatMessage.chat_id == Chat.id) & (
                ChatMessage.id == Chat.id + '-' + Chat.current_message_id
            ))
            .where(*_private_thread_scope(user_id))
            .order_by(Chat.updated_at.desc(), Chat.id)
            .limit(_LISTED)
        )).mappings().all()
    return [
        {
            'id': row['id'], 'updated_at': row['updated_at'],
            **await _job_state(redis, row['id'], row['title'], row['updated_at'],
                               row if row['role'] == 'assistant' else None),
        }
        for row in rows
    ]


async def thread_list(redis, user_id: str) -> str | None:
    """The threads that Wilo's own chat can continue. None when there are none."""
    threads = await _threads(user_id, _LISTED)
    if not threads:
        return None
    waiting = await ChatMessages.get_in_progress_chats([thread.id for thread in threads])
    lines = []
    for thread in threads:
        state = 'finished'
        if waiting.get(thread.id):
            state = 'waits for their answer in the thread'
        elif await has_active_runs(redis, thread.id):
            state = 'working'
        used = f'{datetime.fromtimestamp(thread.updated_at, WIB):%Y-%m-%d %H:%M}'
        lines.append(f'{thread.id} | {" ".join(thread.title.split())} | {state} | last used {used} WIB')
    return '<threads>\n' + '\n'.join(lines) + '\n</threads>'


async def work_in_thread(
    task: str,
    title: str = '',
    thread_id: str = '',
    __request__: Request = None,
    __user__: dict = None,
    __metadata__: dict = None,
) -> str:
    """
    Do a longer job in a thread of its own, so this chat stays short. Use it when the person asks for work that takes
    several lookups or gives a long result, such as a recap, a comparison, a report or research. Also use it when they
    come back to such a job: list_threads shows the threads they have, and finished ones can be continued too. If two
    threads fit, ask which one they mean.
    Answer here yourself when a lookup or two is enough, and when they ask about a result: view_chat reads a thread.
    Stay here too for a change in V3, a target, a blocker, a question to a colleague, and work on a file they attached.
    A thread can only look things up, and does not see this chat or its files.
    A card in this chat shows the progress, and once the thread is done, the app posts your reply with the result here.
    So for now say in one short sentence that you will come back with it, without repeating the job or promising a time.

    :param task: The whole job in the person's language: the goal, every fact, name and ID it needs from this chat, and what counts as finished. For a thread you continue, what to add or change
    :param title: For a new thread. What it is about in 3 to 6 words, such as "Rekap piutang PT Maju"
    :param thread_id: To continue a thread, its ID from list_threads. Leave it out for a new one
    :return: JSON with the thread, or why nothing started
    """
    try:
        result = await _hand_over(
            __request__, UserModel(**__user__), __metadata__, task.strip(), ' '.join(title.split()), thread_id.strip()
        )
    except Exception as error:
        log.warning('Wilo could not hand over a job: %s', type(error).__name__)
        result = {'started': False, 'error': 'Something went wrong and nothing started. Do the job here instead.'}
    return JSONCodec.dumps(result, ensure_ascii=False)


async def _hand_over(request, user: UserModel, metadata: dict, task: str, title: str, thread_id: str) -> dict:
    from open_webui.socket.main import sio
    from open_webui.utils.subagents import get_pending_run, insert_internal_message

    wilo_id, redis = _wilo_chat_id(user.id), request.app.state.redis
    if not task:
        return {'started': False, 'error': 'Write the whole job in task.'}
    threads = {thread.id: thread for thread in await _threads(user.id)}
    if thread_id and thread_id not in threads:
        return {'started': False, 'error': 'They have no thread with this ID. Use one from list_threads, or start a new one.'}
    waiting = await ChatMessages.get_in_progress_chats(list(threads))
    if waiting.get(thread_id):
        return {'started': False, 'error': 'This thread waits for their answer. They have to open it and answer there first.'}
    working = [id for id in waiting if id != thread_id and await has_active_runs(redis, id)]
    if len(working) >= _AT_ONCE:
        return {
            'started': False,
            'error': f'{_AT_ONCE} threads are still working, which is the most at once. Offer to start this one later.',
        }

    new, after = not thread_id, ''
    if new:
        thread_id, title = str(uuid4()), (title or ' '.join(task.split()))[:_TITLE_CHARS]
        await Chats.insert_new_chat(
            thread_id,
            user.id,
            ChatForm(chat={'title': title, 'models': [WILO_MODEL_ID], 'history': {'messages': {}, 'currentId': None}}),
            internal_meta={'internal': True, 'type': 'subagent', 'parent_chat_id': wilo_id, 'wilo_thread': True},
        )
    else:
        title, after = threads[thread_id].title, threads[thread_id].current_message_id or ''
    features = metadata.get('features') or {}
    run = {
        **get_pending_run(metadata),
        'model_id': WILO_MODEL_ID,
        'machine_id': None,
        'features': {name: features[name] for name in ('memory', 'web_search') if name in features},
    }
    try:
        await insert_internal_message(
            request, user, thread_id, after or None, f'<message from="{wilo_id}" title="Wilo">\n{task}\n</message>',
            {'type': 'message'}, run,
        )
    except BaseException:
        if new:
            await Chats.delete_chat_by_id(thread_id)
        raise
    await sio.emit('events', {'chat_id': wilo_id, 'data': {'type': 'chat:children'}}, room=f'user:{user.id}')
    # The card and Wilo's reply follow the first answer after this message. Two jobs that a busy thread reads together
    # share that answer.
    if (job := (thread_id, after)) not in _following:
        _following[job] = asyncio.create_task(_follow(redis, user.id, *job))
        _following[job].add_done_callback(lambda _: _following.pop(job))
    return {'started': True, 'thread_id': thread_id, 'after': after, 'title': title}


async def _follow(redis, user_id: str, thread_id: str, after: str) -> None:
    """Come back to Wilo's own chat when the job is done, when it failed, and when its thread waits for the person."""
    # ponytail: only in memory, so a restart forgets it. The card still shows how the job went.
    said = ''
    try:
        async with asyncio.timeout(_FOLLOW_SECONDS):
            while job := await thread_state(redis, user_id, thread_id, after):
                reply = _reply(thread_id, job)
                if reply != said and await _say(redis, user_id, reply):
                    said = reply
                if job['status'] not in ('running', 'waiting') and reply in ('', said):
                    return
                await asyncio.sleep(_LOOK_SECONDS)
    except Exception as error:
        log.warning('Wilo could not come back with a result: %s', type(error).__name__)


def _reply(thread_id: str, job: dict) -> str:
    """What Wilo says in its own chat. Nothing while the thread works, and nothing when they stopped it themselves."""
    thread = f'[{literal_text(job["title"])}](/c/{thread_id})'
    if job['status'] == 'done':
        return f'{job["result"]}\n\nDetailnya: {thread}' if job['result'] else f'{thread} udah selesai.'
    return {
        'failed': f'Maaf, {thread} gagal di tengah jalan. Kalau mau aku coba lagi, bilang aja.',
        'waiting': f'{thread} butuh persetujuan kamu dulu.',
    }.get(job['status'], '')


async def _say(redis, user_id: str, reply: str) -> bool:
    """Add a reply to Wilo's own chat. The thread wrote it, so no model is asked. False while the chat is busy."""
    chat_id = _wilo_chat_id(user_id)
    if not reply or await has_active_runs(redis, chat_id):
        return False
    async with Chats._chat_transaction(chat_id) as (db, chat):
        if not is_owner_wilo_chat(chat, user_id) or (leaf := await idle_wilo_leaf(db, chat)) is False:
            return False
        message_id = await Chats.append_wilo_message(db, chat, leaf, reply, int(time()))
    await reload_wilo_chat(user_id, chat_id, message_id)
    await send_native_push(user_id, f'wilo.thread:{message_id}', route='threads')
    return True


async def thread_state(redis, user_id: str, thread_id: str, after: str) -> dict | None:
    """How one job goes: the first answer after this message. None when the thread is gone."""
    async with get_async_db() as db:
        thread = (await db.execute(
            select(Chat.id, Chat.user_id, Chat.title, Chat.meta, Chat.updated_at, Chat.current_message_id)
            .where(Chat.id == thread_id, *_private_thread_scope(user_id))
        )).one_or_none()
        if not is_wilo_thread(thread, user_id):
            return None
        rows = await db.execute(
            select(ChatMessage.id, ChatMessage.parent_id, ChatMessage.role).where(ChatMessage.chat_id == thread_id)
        )
        links = {id.removeprefix(f'{thread_id}-'): (parent, role) for id, parent, role in rows}
    replies, at = [], thread.current_message_id
    while at != after and at in links:
        id, (at, role) = at, links.pop(at)
        if role == 'assistant':
            replies.append(id)
    # Someone who edits an earlier message in the thread leaves this job's branch. Then the newest reply counts.
    reply_id = (replies[-1] if (at or '') == after else replies[0]) if replies else None
    reply = await Chats.get_message_by_id_and_message_id(thread_id, reply_id) if reply_id else None
    return await _job_state(redis, thread_id, thread.title, thread.updated_at, reply)


async def _job_state(redis, thread_id: str, title: str, updated_at: int, reply) -> dict:
    result = ''
    if reply and reply.get('done') is not False:
        result = '' if reply.get('error') else _answer(reply)
        status = 'failed' if reply.get('error') else 'done' if result else 'stopped'
        if result and is_policy_answer(reply):
            # Keep reviewed policy text with the thread's citations, not as an uncited new parent answer.
            result = ''
    elif reply and has_pending_tool_approval(reply.get('output')):
        status = 'waiting'
    elif await has_active_runs(redis, thread_id) or time() - updated_at < _STARTING_SECONDS:
        status = 'running'
    else:
        status = 'stopped'
    return {'title': title, 'status': status, 'result': _short(result)}


def _answer(reply: dict) -> str:
    """What a reply says after its last lookup. Empty when it was stopped before the end."""
    if not (output := reply.get('output')):
        content = reply.get('content') or ''
        return content if isinstance(content, str) else get_output_text([{'type': 'message', 'content': content}])
    calls = [index for index, item in enumerate(output) if item.get('type') in ('function_call', 'function_call_output')]
    last = [item for item in output[calls[-1] + 1 if calls else 0:] if not item.get('hidden')]
    return '' if any(item.get('status') == 'incomplete' for item in last) else get_output_text(last)


def _short(answer: str) -> str:
    """The reply that an answer starts with, up to its details."""
    lines = dropwhile(lambda line: not line.strip() or _BELOW.match(line), answer.splitlines())
    reply = '\n'.join(takewhile(lambda line: not _BELOW.match(line), lines)).strip()
    return reply if len(reply) <= _REPLY_CHARS else reply[:_REPLY_CHARS].rsplit(maxsplit=1)[0] + '…'
