"""Chat task usage capture at the model-call boundary.

Run from the repository root with the configured test interpreter:
  python backend/tests/test_chat_task_usage.py
No provider, socket, database write, or app startup.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace


def test_chat_task_usage():
    # Keep import-time environment configuration out of other tests.
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from open_webui.utils import chat, context_compaction
    from starlette.responses import StreamingResponse

    records = []
    outcome = {}

    async def record(chat_id, user_id, model_id, task, usage):
        records.append((chat_id, user_id, model_id, task, usage))

    async def dispatch(request, form_data, user, bypass_filter=False, bypass_system_prompt=False, **_task):
        if isinstance(outcome['value'], BaseException):
            raise outcome['value']
        return outcome['value']

    real_dispatch = chat.dispatch_chat_completion
    chat.record_chat_task_usage = record
    chat.dispatch_chat_completion = dispatch

    user = SimpleNamespace(
        id='owner',
        role='admin',
        model_dump=lambda: {'id': 'owner', 'name': 'Owner', 'email': 'owner@example.test', 'role': 'admin'},
    )
    request = SimpleNamespace(state=SimpleNamespace())
    usage = {'prompt_tokens': 7, 'completion_tokens': 4}

    async def run(task_chat_id='chat-1', *, stream=False):
        form_data = {'model': 'm', 'messages': [], 'stream': stream}
        return await chat.generate_chat_completion(
            request, form_data, user, task='title_generation', task_chat_id=task_chat_id
        )

    # A client-set metadata.task never turns an ordinary chat call into a task call.
    outcome['value'] = {'choices': [], 'usage': usage}
    ordinary = {'model': 'm', 'messages': [], 'metadata': {'task': 'title_generation', 'chat_id': 'chat-1'}}
    assert await chat.generate_chat_completion(request, ordinary, user) is outcome['value']
    assert records == []

    # Only a saved chat holds task usage, and a chat ID that is not a string is never looked at.
    for task_chat_id in ('temporary:abc', 'channel:abc', '', None, 123):
        await run(task_chat_id)
    assert records == []

    # One call, one record. Missing usage stays missing; a reply that reports an error is partial.
    await run()
    assert records == [('chat-1', 'owner', 'm', 'title_generation', usage)]
    outcome['value'] = {'choices': []}
    await run()
    assert records[-1] == ('chat-1', 'owner', 'm', 'title_generation', None)
    outcome['value'] = {'error': {'detail': 'boom'}, 'usage': usage}
    await run()
    assert records[-1][4] == {**usage, 'incomplete': True}

    # A failed or cancelled call is recorded as unmeasured, and the failure still reaches the caller.
    for failure in (RuntimeError('provider down'), asyncio.CancelledError()):
        outcome['value'] = failure
        before = len(records)
        try:
            await run()
        except BaseException as error:
            assert error is failure
        else:
            raise AssertionError('the failure was swallowed')
        assert len(records) == before + 1 and records[-1][4] is None

    # The saved chat and the task reach the provider whatever the request's own metadata says.
    sent = []

    async def models_of(request, user, model_id):
        return {'m': {'id': 'm', 'owned_by': 'openai'}}

    async def provider(*, request, form_data, user):
        sent.append(form_data['metadata'])
        return {'choices': []}

    chat.get_chat_models, chat.generate_openai_chat_completion = models_of, provider
    shared = SimpleNamespace(
        state=SimpleNamespace(metadata={'chat_id': 'other-chat', 'task': 'client', 'files': ['f']})
    )
    await real_dispatch(
        shared,
        {'model': 'm', 'messages': [], 'metadata': {'task_body': {}}},
        user,
        True,
        False,
        task='title_generation',
        task_chat_id='chat-1',
    )
    assert sent == [{'task_body': {}, 'files': ['f'], 'chat_id': 'chat-1', 'task': 'title_generation'}]

    # Streamed tasks pass through unchanged and are recorded once, before the final frame is delivered.
    def sse(*frames):
        async def body():
            for frame in frames:
                yield frame

        return StreamingResponse(body(), media_type='text/event-stream')

    async def stream(*frames, stop_after=None):
        outcome['value'] = sse(*frames)
        before = len(records)
        response = await run(stream=True)
        assert len(records) == before
        seen, counts = [], []
        iterator = response.body_iterator
        async for chunk in iterator:
            seen.append(chunk)
            counts.append(len(records) - before)
            if len(seen) == stop_after:
                await iterator.aclose()
                break
        return seen, counts, records[before:]

    text = 'data: {"choices": [{"delta": {"content": "hi"}}]}\n\n'
    counted = 'data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 4}}\n\n'
    done = 'data: [DONE]\n\n'

    seen, counts, recorded = await stream(text, counted, done)
    assert seen == [text, counted, done] and counts == [0, 0, 1]
    assert recorded[0][:4] == ('chat-1', 'owner', 'm', 'title_generation')
    assert recorded[0][4]['input_tokens'] == 7 and recorded[0][4]['output_tokens'] == 4
    assert 'incomplete' not in recorded[0][4]

    completed = (
        'data: {"type": "response.completed", "response": {"usage": {"input_tokens": 5, "output_tokens": 2}}}\n\n'
    )
    seen, counts, recorded = await stream('event: response.completed\n'.encode(), completed.encode())
    assert counts == [0, 1] and recorded[0][4]['input_tokens'] == 5 and 'incomplete' not in recorded[0][4]

    # Unmeasured, unreadable, failed, and abandoned streams are all partial; none is counted twice.
    _, _, recorded = await stream(text, done)
    assert [item[4] for item in recorded] == [None]
    _, _, recorded = await stream(counted, 'data: {"usage": {"prompt_tokens": 9\n', done)
    assert len(recorded) == 1 and recorded[0][4]['incomplete'] is True and recorded[0][4]['input_tokens'] == 7
    _, _, recorded = await stream(counted, 'data: {"error": {"message": "boom"}}\n\n', done)
    assert len(recorded) == 1 and recorded[0][4]['incomplete'] is True
    _, _, recorded = await stream(counted, text, done, stop_after=1)
    assert len(recorded) == 1 and recorded[0][4]['incomplete'] is True

    # Compaction: the saved chat comes from the chat being compacted, never from the request's own metadata.
    models = {'m': {'id': 'm', 'owned_by': 'openai'}}
    thread = {
        'u1': {'id': 'u1', 'role': 'user', 'content': 'Earlier question', 'parentId': None},
        'a1': {'id': 'a1', 'role': 'assistant', 'content': 'Recent answer', 'parentId': 'u1', 'model': 'm'},
    }
    saved = []

    async def load_config():
        return {'enable': True, 'prompt_template': ''}

    async def get_many(*keys):
        return {}

    async def messages_of(chat_id):
        return thread

    async def upsert(chat_id, message_id, message, *, touch=True):
        saved.append((chat_id, message_id, message))

    context_compaction._load_config = load_config
    context_compaction.Config = SimpleNamespace(get_many=get_many)
    context_compaction.Chats = SimpleNamespace(
        get_messages_map_by_chat_id=messages_of, upsert_message_to_chat_by_id_and_message_id=upsert
    )
    outcome['value'] = {'choices': [{'message': {'content': 'summary text'}}], 'usage': usage}

    before = len(records)
    row = SimpleNamespace(id='chat-1', current_message_id='a1', chat={})
    result = await context_compaction.compact_chat_branch(request, user, row, 'm', models)
    assert result['compacted'] is True
    assert saved == [('chat-1', 'a1', {'contextSummary': 'summary text', 'contextSummaryReplyId': None})]
    assert records[before:] == [('chat-1', 'owner', 'm', 'context_compaction', usage)]

    before = len(records)
    other = SimpleNamespace(state=SimpleNamespace(metadata={'chat_id': 'other-chat'}))
    split = context_compaction.MessageSplit(
        [],
        None,
        [{'role': 'user', 'content': 'Earlier question'}],
        [{'role': 'assistant', 'id': 'a1', 'content': 'Recent answer'}],
    )
    _, summary, dropped = await context_compaction.compact_messages(
        other, None, user, split, {'chat_id': 'chat-1', 'message_id': 'a2'}, 'm', models
    )
    assert summary == 'summary text' and len(dropped) == 1
    assert records[before:] == [('chat-1', 'owner', 'm', 'context_compaction', usage)]

    print('chat task usage capture, stream, failure, and compaction checks passed')


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-chat-task-usage-') as directory:
        os.environ.update(
            {
                'PYTHON_DOTENV_DISABLED': '1',
                'FROM_INIT_PY': 'false',
                'ENABLE_DB_MIGRATIONS': 'false',
                'DATA_DIR': directory,
                'STATIC_DIR': str(Path(directory) / 'static'),
                'DATABASE_URL': f'sqlite:///{directory}/test.db',
                'DATABASE_SCHEMA': 'main',
                'DATABASE_TYPE': '',
                'DATABASE_USER': '',
                'DATABASE_PASSWORD': '',
                'DATABASE_HOST': '',
                'DATABASE_PORT': '',
                'DATABASE_NAME': '',
                'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
                'WEBUI_AUTH': 'true',
                'WEBUI_SECRET_KEY': os.urandom(32).hex(),
                'WEBUI_JWT_SECRET_KEY': '',
                'LICENSE_BLOB_PATH': '',
                'ENV': 'test',
                'OFFLINE_MODE': 'true',
                'USE_SLIM_DOCKER': 'true',
                'ENABLE_FUNCTIONS': 'false',
                'ENABLE_TOOLS': 'false',
                'REDIS_URL': '',
                'WEBSOCKET_REDIS_URL': '',
                'WEBSOCKET_MANAGER': '',
            }
        )
        asyncio.run(_check())
