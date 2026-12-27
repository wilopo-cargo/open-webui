"""Exercise Wilo call holds through the timer and internal message workers."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from time import time_ns
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def test_wilo_calls():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from fastapi import FastAPI, Request
    from open_webui.internal.db import Base, async_engine, get_async_db
    from open_webui.models.auths import Auth
    from open_webui.models.chat_messages import ChatMessage
    from open_webui.models.chats import Chat, ChatForm, Chats, _wilo_chat_id
    from open_webui.models.users import User, Users
    from open_webui.runs import cleanup_run, create_run
    from open_webui.socket.main import sio
    from open_webui.utils import subagents, timers, wilo_calls

    async with async_engine.begin() as connection:
        tables = [Auth.__table__, Chat.__table__, ChatMessage.__table__, User.__table__]
        await connection.run_sync(lambda db: Base.metadata.create_all(db, tables=tables))
    async with get_async_db() as db:
        db.add(User(id='owner', name='Owner', email='owner@example.test', role='admin',
                    last_active_at=1, created_at=1, updated_at=1))
        db.add(Auth(id='owner', email='owner@example.test', password='fixture', active=True))
        await db.commit()
    owner = await Users.get_user_by_id('owner')
    wilo_id = _wilo_chat_id(owner.id)
    ordinary_id = 'ordinary'
    run = {'model_id': 'fixture-model'}
    for chat_id, meta in ((wilo_id, {'wilo': True}), (ordinary_id, {})):
        root = {'id': 'root', 'role': 'assistant', 'content': 'Ready.', 'done': True, 'timestamp': 1}
        await Chats.insert_new_chat(
            chat_id,
            owner.id,
            ChatForm(chat={'history': {'currentId': 'root', 'messages': {'root': root}}}),
            internal_meta=meta,
        )

    app = FastAPI()
    app.state.redis = None
    request = Request({'type': 'http', 'app': app})
    deliveries = asyncio.Queue()

    async def complete(_request, payload, *, user):
        await Chats.upsert_message_to_chat_by_id_and_message_id(
            payload['chat_id'], payload['id'], {'done': True, 'content': 'Handled.'}
        )
        deliveries.put_nowait(payload)

    app.state.CHAT_COMPLETION_HANDLER = complete

    async def history(chat_id):
        return (await Chats.get_chat_by_id(chat_id)).chat['history']

    async def delivered(chat_id, prompt, parent):
        payload = await asyncio.wait_for(deliveries.get(), 5)
        assert payload['chat_id'] == chat_id and payload['messages'][-1]['content'] == prompt
        saved = await history(chat_id)
        reply = saved['messages'][saved['currentId']]
        assert reply['id'] == payload['id'] and reply['content'] == 'Handled.'
        message = saved['messages'][reply['parentId']]
        assert (message['content'], message['parentId']) == (prompt, parent)
        return reply['id']

    async def report(chat_id, parent, content):
        await subagents.insert_internal_message(request, owner, chat_id, parent, content, {'type': 'subagent'}, run)

    async def call(call_id, action):
        assert await wilo_calls.update_wilo_call(wilo_id, owner.id, call_id, action)

    now = 1000.0
    parked, release = asyncio.Event(), asyncio.Event()

    async def poll(_seconds):
        parked.set()
        await release.wait()

    try:
        with (
            patch.object(wilo_calls, 'time', lambda: now),
            patch.object(wilo_calls, 'asyncio', SimpleNamespace(sleep=poll)),
            patch.object(sio, 'emit', new_callable=AsyncMock) as emit,
        ):
            before = await history(wilo_id)
            await call('timer-call', 'start')
            created = await timers.create_timer(
                prompt='Check the order.',
                at='1s',
                cancel_on=None,
                request=request,
                user_data=owner.model_dump(),
                metadata=run,
                parent_chat_id=wilo_id,
                parent_message_id='root',
            )
            assert json.loads(created)['status'] == 'set'
            ((timer_id, claim_id),) = await timers.claim_due_timers(time_ns() + 2_000_000_000)
            await timers.execute_due_timer(app, timer_id, claim_id)
            assert await history(wilo_id) == before
            assert deliveries.empty()
            emit.assert_not_awaited()

            # An ordinary chat still answers while the same owner is in a Wilo call.
            await report(ordinary_id, 'root', 'Ordinary report.')
            await delivered(ordinary_id, 'Ordinary report.', 'root')
            await call('timer-call', 'end')
            ((retry_id, retry_claim),) = await timers.claim_due_timers(time_ns())
            assert retry_id == timer_id
            await timers.execute_due_timer(app, retry_id, retry_claim)
            parent = await delivered(wilo_id, 'Check the order.', 'root')
            assert not await timers.claim_due_timers(time_ns())

            # A report that arrives during a call must not add a branch before the lease expires.
            before = await history(wilo_id)
            await call('expired-call', 'start')
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                tasks.create_task(report(wilo_id, parent, 'Report during call.'))
                await parked.wait()
                assert deliveries.empty() and await history(wilo_id) == before
                now += wilo_calls._CALL_LEASE_SECONDS
                release.set()
                parent = await delivered(wilo_id, 'Report during call.', parent)

            # A report already queued before the call must not intercept a real user message.
            parked.clear()
            release.clear()
            stopped = asyncio.Event()
            await Chats.upsert_message_to_chat_by_id_and_message_id(wilo_id, parent, {'done': False})
            run_id, active = await create_run(None, stopped.wait(), id=wilo_id)
            try:
                await report(wilo_id, parent, 'Report queued before call.')
                await call('queue-call', 'start')
                assert await subagents.queue_user_message(
                    request, wilo_id, owner, {'id': 'user-turn', 'content': 'Keep talking.'}, parent
                )
                await Chats.upsert_message_to_chat_by_id_and_message_id(wilo_id, parent, {'done': True})
            finally:
                stopped.set()
                await active
                await cleanup_run(None, run_id, wilo_id)

            async with asyncio.timeout(5):
                await subagents.process_pending_internal_messages(request, wilo_id, owner.id, run)
                interactive = await delivered(wilo_id, 'Keep talking.', parent)
                await parked.wait()
                assert deliveries.empty()
                await call('queue-call', 'end')
                release.set()
                await delivered(wilo_id, 'Report queued before call.', interactive)
    finally:
        await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-calls-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'LICENSE_BLOB_PATH': '',
            'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true',
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '',
        })
        asyncio.run(_check())
