"""Run directly or with pytest. Uses a disposable SQLite database and no app lifespan."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace


def test_chat_token_usage():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from unittest.mock import patch

    import httpx
    from fastapi import FastAPI, HTTPException, Request
    from sqlalchemy import update

    from open_webui.internal.db import Base, async_engine, get_async_db_context
    from open_webui.models.chat_messages import ChatMessage
    from open_webui.models.chat_task_usage import ChatTaskUsage, record_chat_task_usage
    from open_webui.models.chats import Chat
    from open_webui.routers import chats
    from open_webui.runs import cleanup_run, create_run
    from open_webui.utils.auth import get_verified_user
    from open_webui.utils.response import merge_usage

    def chat(chat_id, *, owner='alice', **meta):
        return Chat(id=chat_id, user_id=owner, title='Private chat', chat={'history': 'private'}, meta=meta,
                    tracks_task_usage=True)

    def message(message_id, chat_id, model_id, usage, *, done=True, user_id='alice', role='assistant', error=None):
        return ChatMessage(id=message_id, chat_id=chat_id, user_id=user_id, model_id=model_id, role=role,
                           usage=usage, done=done, error=error, content='Private message', output=['Private output'])

    def counts(input_tokens, output_tokens, total_tokens, cached_tokens, partial=False):
        return dict(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens,
                    cached_tokens=cached_tokens, partial=partial)

    def row(source, model_id, *args, **kwargs):
        return dict(source=source, model_id=model_id, **counts(*args, **kwargs))

    async with async_engine.begin() as connection:
        await connection.run_sync(lambda db: Base.metadata.create_all(
            db, tables=[Chat.__table__, ChatMessage.__table__, ChatTaskUsage.__table__]
        ))

    modes = ('foreground', 'parallel', 'background')
    async with get_async_db_context() as db:
        db.add_all([
            chat('root'), chat('empty'), chat('temporary:session'), chat('partial'),
            *(chat(mode, internal=True, type='subagent', parent_chat_id='root', mode=mode) for mode in modes),
            chat('foreign-child', owner='bob', internal=True, type='subagent', parent_chat_id='root'),
            chat('unrelated-child', internal=True, type='subagent', parent_chat_id='another'),
            chat('not-internal', internal=False, type='subagent', parent_chat_id='root'),
            chat('timer', internal=True, type='timer', parent_chat_id='root'),
        ])
        await db.flush()
        db.add_all([
            message('lead', 'root', 'lead', merge_usage(
                {'prompt_tokens': 10, 'completion_tokens': 3, 'prompt_tokens_details': {'cached_tokens': 0}},
                {'prompt_tokens': 24, 'completion_tokens': 5, 'prompt_tokens_details': {'cached_tokens': 2}},
            )),
            message('claude', 'root', 'claude', {'input_tokens': 6, 'output_tokens': 2, 'total_tokens': 15,
                                                 'cache_read_input_tokens': 4, 'cache_creation_input_tokens': 3,
                                                 'prompt_tokens_details': {'cached_tokens': 4}}),
            message('a', 'foreground', 'worker', {'prompt_eval_count': 9, 'eval_count': 1, 'cache_n': 0}),
            message('b', 'parallel', 'worker', {'input_tokens': 11, 'output_tokens': 2}),
            message('c', 'background', 'worker', {'prompt_n': 11, 'cache_n': 1, 'predicted_n': 3}),
            message('not-assistant', 'root', 'excluded', {'total_tokens': 1000}, role='user'),
            message('other-author', 'root', 'excluded', {'total_tokens': 1000}, user_id='bob'),
            *(message(child, child, 'excluded', {'total_tokens': 1000}, user_id=owner) for child, owner in (
                ('foreign-child', 'bob'), ('unrelated-child', 'alice'), ('not-internal', 'alice'), ('timer', 'alice'),
            )),
            message('missing', 'partial', 'missing', None),
            message('total', 'partial', 'total-only', {'total_tokens': 7}),
            message('paused', 'partial', 'paused', {'input_tokens': 0, 'output_tokens': 0}, done=False),
            message('failed', 'partial', 'failed', {'input_tokens': 3, 'output_tokens': 1}, error={'content': 'secret'}),
            message('incomplete', 'partial', 'incomplete', {'input_tokens': 1, 'output_tokens': 2, 'incomplete': True}),
            message('disputed', 'partial', 'disputed', {'input_tokens': 6, 'output_tokens': 2, 'total_tokens': 10}),
        ])
        await db.commit()

    await record_chat_task_usage('root', 'alice', 'lead', 'title', {
        'prompt_tokens': 3, 'completion_tokens': 1, 'prompt_tokens_details': {'cached_tokens': 2},
    })
    await record_chat_task_usage('foreground', 'alice', 'lead', 'title', {
        'input_tokens': 4, 'output_tokens': 2, 'input_tokens_details': {'cached_tokens': 1},
    })
    await record_chat_task_usage('foreign-child', 'bob', 'excluded', 'title', {'total_tokens': 1000})
    await record_chat_task_usage('root', 'bob', 'excluded', 'title', {'total_tokens': 1000})
    await record_chat_task_usage('partial', 'alice', None, 'tags', None)

    app = FastAPI()
    app.state.redis = None

    def authenticated(request: Request):
        name = request.headers.get('x-test-user')
        if name is None:
            raise HTTPException(status_code=401)
        return SimpleNamespace(id=name, role='admin' if name == 'admin' else 'user')

    app.dependency_overrides[get_verified_user] = authenticated
    app.include_router(chats.router, prefix='/api/v1/chats')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://webui.test') as client:
        async def get(chat_id, user='alice'):
            return await client.get(f'/api/v1/chats/{chat_id}/token-usage',
                                    headers={'x-test-user': user} if user else {})

        response = await get('root')
        assert response.status_code == 200, response.text
        complete = response.json()
        assert complete == dict(**counts(86, 19, 105, 10), legacy=False, rows=[
            row('main', 'claude', 13, 2, 15, 4),
            row('main', 'lead', 34, 8, 42, 2),
            row('subagent', 'worker', 32, 6, 38, 1),
            row('task', 'lead', 7, 3, 10, 3),
        ])
        assert (await get('empty')).json() == dict(**counts(None, None, None, None), legacy=False, rows=[])
        assert (await get('root', user=None)).status_code == 401
        missing = await get('not-found')
        assert missing.status_code == 404
        for enabled in (False, True):
            with patch.object(chats, 'ENABLE_ADMIN_CHAT_ACCESS', enabled):
                assert (await get('root')).json() == complete
                admin = await get('root', 'admin')
                if enabled:
                    assert admin.status_code == 200 and admin.json() == complete
                else:
                    assert admin.status_code == 404 and admin.json() == missing.json()
                for chat_id, viewer in (
                    ('root', 'bob'), ('foreground', 'alice'), ('foreground', 'admin'),
                    ('temporary:session', 'alice'), ('temporary:session', 'admin'), ('not-found', 'admin'),
                ):
                    denied = await get(chat_id, viewer)
                    assert denied.status_code == 404 and denied.json() == missing.json()

        check = (await get('partial')).json()
        assert check == dict(**counts(10, 5, 24, None, partial=True), legacy=False, rows=[
            row('main', 'disputed', 6, 2, 10, None, partial=True),
            row('main', 'failed', 3, 1, 4, None, partial=True),
            row('main', 'incomplete', 1, 2, 3, None, partial=True),
            row('main', 'missing', None, None, None, None, partial=True),
            row('main', 'paused', 0, 0, 0, None, partial=True),
            row('main', 'total-only', None, None, 7, None, partial=True),
            row('task', None, None, None, None, None, partial=True),
        ])

        gate = asyncio.Event()
        run_id, task = await create_run(None, gate.wait(), id='background')
        try:
            assert (await get('root')).json() == {**complete, 'partial': True}
        finally:
            gate.set()
            await task
            await cleanup_run(None, run_id, 'background')
        assert (await get('root')).json() == complete

        for flag, legacy in ((False, False), (None, True)):
            async with get_async_db_context() as db:
                await db.execute(update(Chat).where(Chat.id == 'background').values(tracks_task_usage=flag))
                await db.commit()
            assert (await get('root')).json() == {**complete, 'legacy': legacy, 'partial': True}

    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-chat-token-usage-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(),
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'LICENSE_BLOB_PATH': '', 'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true',
            'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false', 'REDIS_URL': '',
            'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '',
        })
        asyncio.run(_check())
