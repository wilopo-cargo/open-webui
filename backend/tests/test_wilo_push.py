"""Native consent and delivery with real SQLite migrations, real auth, and no Firebase traffic."""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PUSH = '/api/v1/chats/wilo/push'
SESSIONS = '/api/v1/auths/sessions'
EXPORT = '/api/v1/utils/db/download'
FIRST, SECOND, BOB, ROTATED = (f'firebase-test:{name * 30}' for name in ('a', 'b', 'c', 'd'))
PROJECT = 'wilo-fixture-123'


def test_wilo_push():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def _schema(connection):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from open_webui.internal.db import Base
    from open_webui.models.wilo_push import WiloPushDevice, WiloPushEvent

    tables = [table for table in Base.metadata.sorted_tables if table not in (
        WiloPushDevice.__table__, WiloPushEvent.__table__,
    )]
    Base.metadata.create_all(connection, tables=tables)
    versions = Path(__file__).resolve().parents[1] / 'open_webui/migrations/versions'
    for migration in ('e4a9d3c12f86_add_wilo_push', 'b1e4f79901cc_add_wilo_push_destination'):
        spec = importlib.util.spec_from_file_location(migration, versions / f'{migration}.py')
        revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(revision)
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()


async def _check():
    import httpx
    from fastapi import FastAPI
    from open_webui.internal.db import async_engine, get_async_db
    from open_webui.models.auth_sessions import AuthSessions
    from open_webui.models.auths import Auth
    from open_webui.models.chat_messages import ChatMessage
    from open_webui.models.chats import Chat, Chats, _wilo_chat_id
    from open_webui.models.config import Config
    from open_webui.models.feedbacks import Feedback  # noqa: F401 - export guard queries this table
    from open_webui.models.messages import Message  # noqa: F401 - channel_file references this table
    from open_webui.models.users import User
    from open_webui.models.wilo import WiloDevice, delete_wilo_work
    from open_webui.models.wilo_push import WiloPushDevice, WiloPushEvent
    from open_webui.routers import chats, sessions, utils, wilo_push
    from open_webui.utils import wilo_push as delivery
    from open_webui.utils import wilo_urgent
    from open_webui.utils.auth import create_token
    from sqlalchemy import delete, func, select

    async with async_engine.begin() as connection:
        await connection.run_sync(_schema)
    await Config.upsert({'notifications.enable': False})
    app = FastAPI()
    app.state.redis = None
    app.include_router(wilo_push.router, prefix='/api/v1/chats')
    app.include_router(sessions.router, prefix=SESSIONS)
    app.include_router(utils.router, prefix='/api/v1/utils')

    ids = ('alice', 'bob', 'admin', 'new')
    async with get_async_db() as db:
        for user in ids:
            email = f'{user}@example.test'
            db.add_all((
                User(id=user, name=user, email=email, role='admin' if user == 'admin' else 'user',
                     last_active_at=1, created_at=1, updated_at=1),
                Auth(id=user, email=email, password='fixture', active=True, session_stamp=user),
                Chat(id=_wilo_chat_id(user), user_id=user, title='Wilo', chat={}, meta={'wilo': True},
                     wilo_next_brief_at=None if user == 'new' else 0, created_at=1, updated_at=1),
            ))
        await db.commit()

    async def session(user):
        return await AuthSessions.create(user_id=user, refresh_token_id='fixture', expires_at=int(time()) + 3600,
                                         data={'name': 'Wilo mobile'})

    def token(user, sid=None, kind='session'):
        return create_token({'id': user, 'sid': sid, 'typ': kind, 'session_stamp': user,
                             'auth_method': 'password', 'auth_time': int(time())})

    native = {user: await session(user) for user in ids}
    extra = await session('alice')
    alice, bob, admin, newcomer = (token(user, native[user].id) for user in ids)
    other_alice = token('alice', extra.id)
    events, web, answers = [], [], {}
    hidden = set()
    endpoint = 'https://web.push.apple.com/native-test-browser'

    @asynccontextmanager
    async def fcm_post(url, *, headers, json, allow_redirects, timeout):
        assert url == f'https://fcm.googleapis.com/v1/projects/{PROJECT}/messages:send'
        assert headers == {'authorization': 'Bearer fixture'} and not allow_redirects and timeout.total == 8
        message = json['message']
        events.append(message)
        status, details = answers.get(message['token'], (200, []))
        if callable(status):
            status = await status()
        yield SimpleNamespace(status=status, json=AsyncMock(return_value={'error': {'details': details}}))

    async def web_post(url, **_):
        web.append(url)
        return SimpleNamespace(status=201, closed=False, close=lambda: None)

    def fcm_error(code):
        return [{'@type': delivery._ERROR_TYPE, 'errorCode': code}]

    right_model = AsyncMock(side_effect=lambda _request, user: None if user.id in hidden else {'id': 'wilo'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://webui.test') as http:
        async def req(method, credential=None, path=PUSH, **data):
            headers = {'Authorization': f'Bearer {credential}'} if credential else None
            return await http.request(method, path, headers=headers, **data)

        async def register(credential, registration, expected=None):
            body = {'token': registration}
            if expected:
                body['binding_token'] = expected
            return await req('PUT', credential, json=body)

        with (
            patch.object(chats, 'get_available_wilo_model', right_model),
            patch.object(utils, 'ENABLE_ADMIN_EXPORT', True),
            patch.object(delivery, '_headers', AsyncMock(return_value={'authorization': 'Bearer fixture'})),
            patch.object(delivery, 'get_session', AsyncMock(return_value=SimpleNamespace(post=fcm_post))),
            patch.object(wilo_urgent, 'get_session', AsyncMock(return_value=SimpleNamespace(post=web_post))),
            patch.object(wilo_urgent, 'reload_wilo_chat', AsyncMock()),
        ):
            assert (await req('GET')).status_code == 401
            assert (await req('GET', token('alice'))).status_code == 403
            assert (await req('GET', token('alice', native['alice'].id, 'automation'))).status_code == 403
            assert (await req('GET', cookies={'token': alice})).status_code == 403
            assert (await register(newcomer, FIRST)).status_code == 409
            with patch.object(delivery, '_PROJECT_ID', ''):
                assert (await req('GET', alice)).json()['available'] is False
                assert (await register(alice, FIRST)).status_code == 503
                await delivery.send_native_push('alice', 'disabled')
            assert not events

            bad = await register(alice, FIRST + ' invalid')
            assert bad.status_code == 422 and FIRST not in bad.text
            enabled = await register(alice, FIRST)
            assert enabled.status_code == 200 and enabled.headers['cache-control'] == 'no-store'
            assert FIRST not in enabled.text and 'alice' not in enabled.text
            first_binding = enabled.json()['binding_token']
            assert (await register(alice, FIRST)).json()['binding_token'] == first_binding
            collision = await register(bob, FIRST)
            assert collision.status_code == 409 and FIRST not in collision.text
            assert (await req('GET', bob)).json()['binding_token'] is None
            assert (await req('DELETE', other_alice)).status_code == 200
            assert (await req('GET', alice)).json()['binding_token'] == first_binding
            second = await register(other_alice, SECOND)
            assert second.status_code == 200
            second_binding = second.json()['binding_token']
            assert (await register(bob, BOB)).status_code == 200

            await delivery.send_native_push('alice', 'bad-route', 'https://example.test/alice')
            assert not events
            await wilo_urgent.set_device('alice', endpoint, True)
            private_text = 'Private work for Alice goes only in her chat.'
            async with Chats._chat_transaction(_wilo_chat_id('alice')) as (db, chat):
                message_id, told = await wilo_urgent.speak_up(db, chat, None, private_text, {'id': 'wilo'}, int(time()))
            async with get_async_db() as db:
                chat = await db.get(Chat, _wilo_chat_id('alice'))
                assert chat.meta['wilo_activity']['urgent_message_id'] == message_id
            await wilo_urgent.notify('alice', message_id, told)
            await delivery.send_native_push('alice', f'wilo.urgent:{message_id}')
            assert web == [endpoint]
            assert sorted(message['token'] for message in events) == sorted([FIRST, SECOND])
            assert all(message['data']['route'] == 'chat' and set(message['data']) == {'route', 'binding_token', 'occurrence'}
                       for message in events)
            assert all(message['notification'] and message['android']['notification']['visibility'] == 'PRIVATE'
                       for message in events)
            for private in ('alice', 'example.test', private_text, message_id, _wilo_chat_id('alice')):
                assert private not in json.dumps(events)
            async with get_async_db() as db:
                assert list(await db.scalars(select(WiloDevice.endpoint))) == [endpoint]

            async def open_event(credential, binding, event):
                return await req('POST', credential, f'{PUSH}/open', json={'binding_token': binding, 'occurrence': event})

            occurrence = events[0]['data']['occurrence']
            assert (await open_event(alice, first_binding, occurrence)).json() == {'kind': 'message', 'id': message_id}
            assert (await open_event(bob, (await req('GET', bob)).json()['binding_token'], occurrence)).status_code == 404
            assert (await open_event(other_alice, first_binding, occurrence)).status_code == 404
            assert (await open_event(alice, first_binding, '0' * 32)).status_code == 404

            from open_webui.utils.tool_approval import notify_pending_approval

            call = {'type': 'function_call', 'status': 'pending', 'call_id': 'first', 'arguments': private_text}
            queued = {**call, 'status': 'queued', 'call_id': 'next'}
            count = len(events)
            await notify_pending_approval('alice', 'unrelated', 'reply', [call])
            await notify_pending_approval('alice', _wilo_chat_id('alice'), 'reply', [queued])
            assert len(events) == count
            for _ in range(2):
                await notify_pending_approval('alice', _wilo_chat_id('alice'), 'reply', [call, queued])
            assert len(events) == count + 2 and private_text not in json.dumps(events)
            tapped = await open_event(alice, first_binding, events[-1]['data']['occurrence'])
            assert tapped.json() == {'kind': 'approval', 'id': 'reply', 'call_id': 'first'}
            await notify_pending_approval('alice', _wilo_chat_id('alice'), 'reply', [
                call, {'type': 'function_call_output', 'call_id': 'first'}, {**queued, 'status': 'pending'},
            ])
            assert len(events) == count + 4
            assert (await open_event(alice, first_binding, events[-1]['data']['occurrence'])).json()['call_id'] == 'next'
            await notify_pending_approval('alice', _wilo_chat_id('alice'), 'reply', [
                {**call, 'call_id': 'private', 'hidden': True},
                {**call, 'call_id': 'resolved', 'agent_resolution': {'action': 'approve'}},
                {**call, 'call_id': 'explicit', 'status': 'requires_approval'},
            ])
            assert (await open_event(alice, first_binding, events[-1]['data']['occurrence'])).json()['call_id'] == 'explicit'

            # Socket-only consent cards remain bound to the active session. The alert only locates the message.
            with patch.object(delivery.asyncio, 'sleep', new_callable=AsyncMock):
                await delivery.notify_live_decision('alice', _wilo_chat_id('alice'), 'card', 'prompt')
            assert (await open_event(alice, first_binding, events[-1]['data']['occurrence'])).json() == {
                'kind': 'message', 'id': 'card',
            }
            assert 'prompt' not in json.dumps(events) and 'card' not in json.dumps(events)

            # A failed request for one token cannot invalidate a newer token from the same session.
            async def rotate_during_send():
                updated = await register(alice, ROTATED, first_binding)
                assert updated.status_code == 200 and updated.json()['binding_token'] != first_binding
                return 404

            answers[FIRST] = (rotate_during_send, fcm_error('UNREGISTERED'))
            answers[SECOND] = (404, [])  # A bad project, not an invalid device token.
            await asyncio.gather(
                delivery.send_native_push('alice', 'rotation', 'threads'),
                delivery.send_native_push('alice', 'rotation', 'threads'),
            )
            assert sum(message['data']['route'] == 'threads' for message in events) == 2
            current = (await req('GET', alice)).json()
            assert current['binding_token'] != first_binding and not current['needs_token']
            assert not (await req('GET', other_alice)).json()['needs_token']
            answers[SECOND] = (404, fcm_error('UNREGISTERED'))
            await delivery.send_native_push('alice', 'terminal', 'decisions')
            assert (await req('GET', other_alice)).json()['needs_token']
            assert {message['data']['route'] for message in events[-2:]} == {'decisions'}
            assert (await open_event(alice, first_binding, occurrence)).status_code == 404

            # Removing a session in Open WebUI removes its token too, including with SQLite foreign_keys off.
            revoke = await req('DELETE', other_alice, f'{SESSIONS}/{native["alice"].id}')
            assert revoke.status_code == 200 and (await req('GET', alice)).status_code == 401
            async with get_async_db() as db:
                assert await db.get(WiloPushDevice, native['alice'].id) is None
            count = len(events)
            await delivery.send_native_push('alice', 'revoked')
            assert len(events) == count

            hidden.add('alice')
            assert (await req('GET', other_alice)).status_code == 404
            assert (await req('DELETE', other_alice)).json()['binding_token'] is None
            hidden.remove('alice')
            stale = await register(other_alice, SECOND, second_binding)
            assert stale.json()['binding_token'] is None  # A delayed rotation cannot undo opt-out.

            assert await Chats.delete_chat_by_id_and_user_id(_wilo_chat_id('bob'), 'bob')
            async with get_async_db() as db:
                assert await db.get(WiloPushDevice, native['bob'].id) is None
                # Seed records with no chat to test the raw export guard independently of chat privacy.
                await db.execute(delete(ChatMessage))
                await db.execute(delete(Chat))
                db.add(WiloPushDevice(session_id=native['bob'].id, user_id='bob', session_stamp='bob',
                                      token=BOB, binding_token='old-binding', updated_at=1))
                await db.commit()
            assert (await req('GET', admin, EXPORT)).status_code == 403
            async with get_async_db() as db:
                await delete_wilo_work('bob', db)
                assert await db.get(WiloPushDevice, native['bob'].id) is None
                db.add(WiloPushEvent(user_id='bob', event_hash='prior-occurrence', sent_at=1))
                await db.commit()
            assert (await req('GET', admin, EXPORT)).status_code == 403
            async with get_async_db() as db:
                for user in ('alice', 'bob'):
                    await delete_wilo_work(user, db)
                await db.commit()
                assert not await db.scalar(select(func.count()).select_from(WiloPushEvent))
            assert (await req('GET', admin, EXPORT)).content.startswith(b'SQLite format 3\0')
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='wilo-push-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'LICENSE_BLOB_PATH': '',
            'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true', 'ENABLE_TOOL_SERVERS': 'true',
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '', 'WILO_FCM_PROJECT_ID': PROJECT,
        })
        asyncio.run(_check())
