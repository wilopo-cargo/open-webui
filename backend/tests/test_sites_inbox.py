"""Sites inbox delivery and decisions against disposable SQLite and an ASGI client."""

import asyncio
import os
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

OWNER_EMAIL = 'owner@wilopocargo.id'
APP_EMAIL = 'requester@wilopocargo.id'
DATASET_ID = 'ab234567-1234-4142-8abc-123456789000'


def test_sites_inbox():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def requested(**changes):
    revision = str(uuid4())
    return {
        'event': 'requested',
        'dataset_id': DATASET_ID,
        'name': 'receivables_snapshot',
        'slug': 'balance-snapshot',
        'owner': OWNER_EMAIL,
        'app_owner': APP_EMAIL,
        'revision': revision,
        'request_revision': revision,
        'permissions': {'select': 'own', 'insert': True},
        'viewers': ['viewer@wilopocargo.id'],
        **changes,
    }


def outcome(event, kind):
    return {**event, 'event': kind, 'revision': str(uuid4()), 'request_revision': event['revision']}


def configure_fixture(directory):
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
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(),
            'LICENSE_BLOB_PATH': '',
            'ENV': 'test',
            'OFFLINE_MODE': 'true',
            'USE_SLIM_DOCKER': 'true',
            'REDIS_URL': '',
            'WEBSOCKET_REDIS_URL': '',
            'WEBSOCKET_MANAGER': '',
        }
    )


@asynccontextmanager
async def inbox_fixture():
    import httpx
    from fastapi import FastAPI, HTTPException, Request
    from open_webui.internal.db import Base, async_engine, get_async_db_context
    from open_webui.models.access_grants import AccessGrant
    from open_webui.models.channels import ChannelMember
    from open_webui.models.config import Config
    from open_webui.models.folders import Folder
    from open_webui.models.groups import Group, GroupMember
    from open_webui.models.notifications import Notification
    from open_webui.models.shared_chats import SharedChat
    from open_webui.models.teams import Team, TeamMember
    from open_webui.models.users import User, Users
    from open_webui.routers import notifications
    from open_webui.utils.auth import get_current_user
    from open_webui.utils.inbox import source_models

    models = [
        *source_models().values(),
        AccessGrant,
        ChannelMember,
        Folder,
        Group,
        GroupMember,
        Notification,
        SharedChat,
        Team,
        TeamMember,
        User,
    ]
    async with async_engine.begin() as connection:
        await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[m.__table__ for m in models]))
    async with get_async_db_context() as db:
        db.add_all(
            [
                User(
                    id=user,
                    name=user,
                    email=APP_EMAIL if user == 'app-owner' else f'{user}@wilopocargo.id',
                    role=role,
                    created_at=1,
                    updated_at=1,
                    last_active_at=1,
                )
                for user, role in [('owner', 'user'), ('app-owner', 'user'), ('other-admin', 'admin')]
            ]
        )
        await db.commit()

    app = FastAPI()

    async def authenticated(request: Request):
        user = await Users.get_user_by_id(request.headers['x-test-user']) if 'x-test-user' in request.headers else None
        if user is None:
            raise HTTPException(401, 'Not authenticated')
        request.state.auth_type = request.headers.get('x-test-auth', 'jwt')
        request.state.claims = {'typ': request.headers.get('x-test-token', 'session')}
        if 'x-test-stale-email' in request.headers:
            user = user.model_copy(update={'email': request.headers['x-test-stale-email']})
        return user

    app.dependency_overrides[get_current_user] = authenticated
    app.include_router(notifications.router, prefix='/api/v1/notifications')
    try:
        with (
            patch.object(Config, 'PERSISTENT_ENABLED', False),
            patch.object(Config, 'DEFAULTS', {'notifications.enable': True}),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://webui.test/api/v1/notifications/'
            ) as client:
                yield client
    finally:
        await async_engine.dispose()


async def check_rollback(inbox, request, outcome):
    insert = inbox.insert_notifications

    async def fail_outcome(**kwargs):
        if kwargs['event_key'].endswith(outcome['revision']):
            raise RuntimeError('inbox storage unavailable')
        return await insert(**kwargs)

    with (
        patch.object(inbox, 'insert_notifications', side_effect=fail_outcome),
        TestCase().assertRaisesRegex(RuntimeError, 'inbox storage unavailable'),
    ):
        await inbox.deliver_dataset_events([request, outcome])


async def _check():
    from fastapi import HTTPException
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.users import User
    from open_webui.socket.main import sio
    from open_webui.utils import inbox, sites

    async with inbox_fixture() as client:

        async def call(method, path, user='owner', **kwargs):
            headers = {'x-test-user': user, **kwargs.pop('headers', {})} if user else {}
            return await client.request(method, path, headers=headers, **kwargs)

        async def items(user='owner', **kwargs):
            response = await call('GET', 'inbox', user, **kwargs)
            assert response.status_code == 200, response.text
            return response.json()['items']

        async def item(event, user='owner'):
            return next((row for row in await items(user) if row['data']['revision'] == event['revision']), None)

        def decision_path(row, decision='approve'):
            return f'inbox/{row["id"]}/dataset/{decision}'

        with (
            patch.object(sio, 'emit', new_callable=AsyncMock) as emit,
            patch.object(sites, 'decide_dataset', new_callable=AsyncMock) as decide,
        ):
            request = requested()
            missing = requested(owner='owner-alias@wilopocargo.id')
            assert await inbox.deliver_dataset_events([request, missing, request]) == [
                request['revision'],
                missing['revision'],
            ]
            assert await inbox.deliver_dataset_events([request]) == [request['revision']]
            assert [call.kwargs['room'] for call in emit.await_args_list] == ['user:owner']
            [row] = await items()
            assert row['event_type'] == 'dataset.requested'
            assert row['object_type'] == 'dataset_access' and row['object_id'] == request['revision']
            assert row['data'] == {
                **{
                    key: request[key]
                    for key in ('dataset_id', 'name', 'slug', 'revision', 'app_owner', 'permissions', 'viewers')
                },
                'status': 'pending',
            }
            assert OWNER_EMAIL not in str(row)
            assert (await call('GET', 'inbox/count')).json() == {'count': 1}
            path = decision_path(row)
            for user in ('other-admin', 'app-owner'):
                assert await items(user) == []
                assert (await call('GET', 'inbox/count', user)).json() == {'count': 0}
                assert (await call('POST', 'inbox/open', user)).json()['acknowledged_count'] == 0
                assert (await call('PATCH', f'inbox/{row["id"]}', user)).status_code == 404
                assert (await call('POST', path, user)).status_code == 404
            assert (await call('POST', path, None)).status_code == 401
            for headers in ({'x-test-auth': 'api_key'}, {'x-test-auth': 'tunnel'}, {'x-test-token': 'device_cookie'}):
                assert (await call('POST', path, headers=headers)).status_code == 403
            decide.assert_not_awaited()

            decide.return_value = 'approved'
            response = await call('POST', path, json={'owner': APP_EMAIL, 'permissions': {'delete': 'all'}})
            assert response.status_code == 200 and response.json() == {'status': 'approved'}, response.text
            _, user, data, decision = decide.await_args.args
            assert user.id == 'owner' and user.email == OWNER_EMAIL and decision == 'approve' and data == row['data']
            assert (await call('POST', path)).status_code == 409
            decide.assert_awaited_once()
            assert (await item(request))['data']['status'] == 'approved'

            approved = outcome(request, 'approved')
            revoked = outcome(approved, 'revoked')
            retry, stale = requested(), requested()
            assert await inbox.deliver_dataset_events([approved, revoked, retry, stale]) == [
                event['revision'] for event in (approved, revoked, retry, stale)
            ]
            for event in (approved, revoked):
                result = await item(event, 'app-owner')
                assert result['event_type'] == f'dataset.{event["event"]}'
                assert result['data']['status'] == event['event']
                assert OWNER_EMAIL not in str(result) and await item(event) is None
                assert (await call('POST', decision_path(result), 'app-owner')).status_code == 404
            retry_path = decision_path(await item(retry), 'reject')
            decide.side_effect = HTTPException(503, 'Publisher unavailable')
            assert (await call('POST', retry_path)).status_code == 503
            assert (await item(retry))['data']['status'] == 'pending'
            decide.side_effect, decide.return_value = None, 'rejected'
            assert (await call('POST', retry_path)).json() == {'status': 'rejected'}
            assert (await item(retry))['data']['status'] == 'rejected'

            stale_path = decision_path(await item(stale))
            decide.side_effect = HTTPException(409, 'Grant changed')
            assert (await call('POST', stale_path)).status_code == 409
            assert (await item(stale))['data']['status'] == 'stale'
            rejected = outcome(stale, 'rejected')
            assert await inbox.deliver_dataset_events([rejected]) == [rejected['revision']]
            assert (await item(stale))['data']['status'] == 'rejected'
            assert (await item(rejected, 'app-owner'))['data']['status'] == 'rejected'

            late = requested()
            late_approved = outcome(late, 'approved')
            assert await inbox.deliver_dataset_events([late_approved]) == [late_approved['revision']]
            assert await inbox.deliver_dataset_events([late]) == [late['revision']]
            assert await item(late) is None

            rolled_back = requested()
            rolled_back_outcome = outcome(rolled_back, 'rejected')
            emit.reset_mock()
            await check_rollback(inbox, rolled_back, rolled_back_outcome)
            emit.assert_not_awaited()
            assert await item(rolled_back) is None
            assert await item(rolled_back_outcome, 'app-owner') is None
            assert await inbox.deliver_dataset_events([rolled_back, rolled_back_outcome]) == [
                rolled_back['revision'],
                rolled_back_outcome['revision'],
            ]
            assert (await item(rolled_back))['data']['status'] == 'rejected'

            reassigned = requested()
            await inbox.deliver_dataset_events([reassigned])
            row = await item(reassigned)
            async with get_async_db_context() as db:
                owner = await db.get(User, 'owner')
                owner.email = 'new-owner@wilopocargo.id'
                await db.commit()
                replacement = await db.get(User, 'other-admin')
                replacement.email = OWNER_EMAIL
                await db.commit()
            emit.reset_mock()
            decide.reset_mock()
            assert await inbox.deliver_dataset_events([reassigned]) == [reassigned['revision']]
            emit.assert_not_awaited()
            assert await items('other-admin') == []
            for headers in ({}, {'x-test-stale-email': OWNER_EMAIL}):
                assert await items(headers=headers) == []
                assert (await call('GET', 'inbox/count', headers=headers)).json() == {'count': 0}
                assert (await call('POST', 'inbox/open', headers=headers)).json()['items'] == []
                assert (await call('PATCH', f'inbox/{row["id"]}', headers=headers)).status_code == 404
                assert (await call('POST', decision_path(row), headers=headers)).status_code == 404
            decide.assert_not_awaited()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='sites-inbox-test-') as directory:
        configure_fixture(directory)
        asyncio.run(_check())
