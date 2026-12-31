"""Longer jobs in a thread of their own, so Wilo's chat stays short.

A thread is a private chat that Wilo starts from its own. It runs as Wilo and can only look things up. It never writes
in Wilo's chat: a card there follows its reply. Archiving a thread closes it.
"""

import logging
from datetime import datetime
from time import time
from uuid import uuid4

from fastapi import Request
from sqlalchemy import select

from open_webui.internal.db import get_async_db
from open_webui.models.chat_messages import ChatMessage, ChatMessages
from open_webui.models.chats import WILO_MODEL_ID, Chat, ChatForm, Chats, _wilo_chat_id, is_wilo_thread
from open_webui.models.config import Config
from open_webui.models.users import UserModel
from open_webui.runs import has_active_runs
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import get_output_text
from open_webui.utils.session_records import has_pending_tool_approval
from open_webui.utils.wilo import WIB

log = logging.getLogger(__name__)

THREADS_KEY = 'wilo.threads'
_AT_ONCE = 3  # Working threads for one person. Everyone shares the model's quota.
_LISTED = 15
_TITLE_CHARS = 60
_RESULT_CHARS = 300
_STARTING_SECONDS = 60  # Between saving a reply and its run. Without a run after that, the server stopped.
# The app's own tools that only look something up. Of the connected servers, a thread gets what they mark as read-only.
_LOOKUPS = {
    'get_current_timestamp', 'search_web', 'fetch_url', 'search_chats', 'view_chat', 'search_memories', 'list_memories',
    'list_memory_paths', 'read_memory_path', 'list_knowledge', 'search_knowledge_bases', 'query_knowledge_bases',
    'search_knowledge_files', 'grep_knowledge_files', 'query_knowledge_files', 'view_file', 'list_chat_files',
    'query_chat_files', 'grep_chat_files', 'view_skill', 'read_skill_file', 'grep_skill_files',
}
THREAD_PROMPT = """# This chat is a thread

Wilo's own chat handed this job over, so that chat stays short. Do the whole job here. The job and what comes later arrive as messages from Wilo's own chat, or the employee writes here. You can't see Wilo's own chat.

You can only look things up here. Nothing in V3, email or another app can be changed or sent from a thread, and you can't make files. If the job needs that, prepare the text or the values, and say they can ask for the change in Wilo's own chat.

Start your final answer with one or two short sentences that give the result, without a heading, list or table. Wilo's own chat shows only that part. Put the details below it. If you miss something that only the employee knows, do what you can first, and make that question your first sentence."""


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


async def _threads(user_id: str) -> list:
    """This person's threads that are not archived, the last used first. Finished ones can be continued too."""
    async with get_async_db() as db:
        return list(await db.execute(
            select(Chat.id, Chat.title, Chat.updated_at, Chat.current_message_id)
            .where(Chat.user_id == user_id, Chat.meta['wilo_thread'].as_boolean().is_(True), Chat.archived.is_not(True))
            .order_by(Chat.updated_at.desc(), Chat.id)
        ))


async def thread_list(redis, user_id: str) -> str | None:
    """The threads that Wilo's own chat can continue. None when there are none."""
    threads = (await _threads(user_id))[:_LISTED]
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
    A card in this chat shows the progress and the result. So reply with one short sentence after this, without
    repeating the job or promising a time.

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
    # The card follows the first reply after this message.
    return {'started': True, 'thread_id': thread_id, 'after': after, 'title': title}


async def thread_state(redis, user_id: str, thread_id: str, after: str) -> dict | None:
    """What the card of one job shows: the first reply after this message. None when the thread is gone."""
    async with get_async_db() as db:
        thread = (await db.execute(
            select(Chat.id, Chat.user_id, Chat.title, Chat.meta, Chat.updated_at, Chat.current_message_id)
            .where(Chat.id == thread_id)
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

    result = ''
    if reply and reply.get('done') is not False:
        result = '' if reply.get('error') else _answer(reply)
        status = 'failed' if reply.get('error') else 'done' if result else 'stopped'
    elif reply and has_pending_tool_approval(reply.get('output')):
        status = 'waiting'
    elif await has_active_runs(redis, thread_id) or time() - thread.updated_at < _STARTING_SECONDS:
        status = 'running'
    else:
        status = 'stopped'
    return {'title': thread.title, 'status': status, 'result': _short(result)}


def _answer(reply: dict) -> str:
    """What a reply says after its last lookup. Empty when it was stopped before the end."""
    if not (output := reply.get('output')):
        return reply.get('content') or ''
    calls = [index for index, item in enumerate(output) if item.get('type') in ('function_call', 'function_call_output')]
    last = output[calls[-1] + 1 if calls else 0:]
    return '' if any(item.get('status') == 'incomplete' for item in last) else get_output_text(last)


def _short(answer: str) -> str:
    """The sentences that an answer starts with."""
    parts = [part.strip() for part in answer.split('\n\n') if part.strip()]
    first = next((part for part in parts if not part.startswith(('#', '|', '```'))), '')
    return first if len(first) <= _RESULT_CHARS else first[:_RESULT_CHARS].rsplit(' ', 1)[0] + '…'
