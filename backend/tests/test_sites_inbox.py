"""Sites inbox delivery and decisions against disposable SQLite and an ASGI client."""

import asyncio
import os
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

OWNER_EMAIL = 'owner@wilopocargo.id'
APP_EMAIL = 'requester@wilopocargo.id'
DATASET_ID = 'ab234567-1234-4142-8abc-123456789000'
PUBLISHER = 'https://publisher.apps.example.test'
PUBLISHER_TOKEN = 'fixture-publisher'
JWT_SECRET = 'fixture-workers-jwt-secret-not-for-production'
API_KEY = 'sk-fixture-sites-admin'
SESSION_STAMP = 'fixture-session-stamp'
VALVES = {
    'PUBLISHER_URL': PUBLISHER,
    'PUBLISHER_TOKEN': PUBLISHER_TOKEN,
    'OPENWEBUI_JWT_SECRET': JWT_SECRET,
    'CF_ACCESS_CLIENT_ID': 'fixture-client',
    'CF_ACCESS_CLIENT_SECRET': 'fixture-access-secret',
}


def test_sites_inbox():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def test_sites_catalog_and_app_access():
    subprocess.run([sys.executable, str(Path(__file__).resolve()), 'app_access'], check=True)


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


def app_requested(**changes):
    revision = str(uuid4())
    return {
        'event': 'requested',
        'title': 'Balance snapshot',
        'slug': 'balance-snapshot',
        'owner': OWNER_EMAIL,
        'requester': APP_EMAIL,
        'revision': revision,
        'request_revision': revision,
        'requested_role': 'viewer',
        **changes,
    }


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
            'WEBUI_AUTH_TRUSTED_EMAIL_HEADER': '',
            'WEBUI_SECRET_KEY': os.urandom(32).hex(),
            'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(),
            'LICENSE_BLOB_PATH': '',
            'ENV': 'test',
            'OFFLINE_MODE': 'true',
            'USE_SLIM_DOCKER': 'true',
            'REDIS_URL': '',
            'REDIS_SENTINEL_HOSTS': '',
            'REDIS_CLUSTER': 'false',
            'WEBSOCKET_REDIS_URL': '',
            'WEBSOCKET_MANAGER': '',
            'ENABLE_PLUGINS': 'true',
            'ENABLE_TOOLS': 'true',
            'SITES_INBOX_PUBLISHER_URL': PUBLISHER,
        }
    )


@asynccontextmanager
async def inbox_fixture():
    import httpx
    from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
    from open_webui.internal.db import Base, async_engine, get_async_db_context
    from open_webui.models.access_grants import AccessGrant
    from open_webui.models.auths import Auth
    from open_webui.models.channels import ChannelMember
    from open_webui.models.config import Config
    from open_webui.models.folders import Folder
    from open_webui.models.groups import Group, GroupMember
    from open_webui.models.notifications import Notification
    from open_webui.models.shared_chats import SharedChat
    from open_webui.models.teams import Team, TeamMember
    from open_webui.models.tools import Tool
    from open_webui.models.users import ApiKey, User, Users
    from open_webui.routers import notifications, sites
    from open_webui.utils.auth import bearer_security, get_current_user
    from open_webui.utils.inbox import source_models
    from open_webui.utils.valves import encrypt_valves

    models = [
        *source_models().values(),
        AccessGrant,
        ApiKey,
        Auth,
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
        for user, email, role in [
            ('owner', OWNER_EMAIL, 'user'),
            ('app-owner', APP_EMAIL, 'user'),
            ('other-admin', 'other-admin@wilopocargo.id', 'admin'),
            ('pending', 'pending@wilopocargo.id', 'pending'),
            ('external', 'external@wilopocargo.id.example.test', 'admin'),
        ]:
            db.add(User(id=user, name=user, email=email, role=role, created_at=1, updated_at=1, last_active_at=1))
            db.add(Auth(id=user, email=email, password='unused', active=True, session_stamp=SESSION_STAMP))
        db.add(
            ApiKey(
                id='fixture-api-key',
                user_id='other-admin',
                key=sha256(API_KEY.encode()).hexdigest(),
                created_at=1,
                updated_at=1,
            )
        )
        db.add(
            Tool(
                id='wilopo_sites',
                user_id='other-admin',
                name='Sites',
                content='',
                specs=[],
                meta={},
                valves=encrypt_valves(VALVES),
                is_active=True,
                created_at=1,
                updated_at=1,
            )
        )
        await db.commit()

    app = FastAPI()

    async def authenticated(
        request: Request, response: Response, background: BackgroundTasks, token=Depends(bearer_security)
    ):
        if 'x-test-tunnel' in request.headers:
            request.state.tunnel = {'user_id': request.headers['x-test-tunnel']}
        if 'x-test-user' not in request.headers:
            return await get_current_user(request, response, background, token)
        user = await Users.get_user_by_id(request.headers['x-test-user'])
        if user is None:
            raise HTTPException(401, 'Not authenticated')
        request.state.auth_type = request.headers.get('x-test-auth', 'jwt')
        request.state.claims = {'typ': request.headers.get('x-test-token', 'session')}
        if 'x-test-stale-email' in request.headers:
            user = user.model_copy(update={'email': request.headers['x-test-stale-email']})
        if 'x-test-stale-role' in request.headers:
            user = user.model_copy(update={'role': request.headers['x-test-stale-role']})
        return user

    app.dependency_overrides[get_current_user] = authenticated
    app.include_router(notifications.router, prefix='/api/v1/notifications')
    app.include_router(sites.router, prefix='/api/v1/sites')
    try:
        with (
            patch.object(Config, 'PERSISTENT_ENABLED', False),
            patch.object(Config, 'DEFAULTS', {'notifications.enable': True, 'auth.enable_api_keys': True}),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://webui.test/api/v1/notifications/'
            ) as client:
                yield client
    finally:
        await async_engine.dispose()


async def check_rollback(inbox, deliver, request, outcome):
    insert = inbox.insert_notifications

    async def fail_outcome(**kwargs):
        if kwargs['event_key'].endswith(outcome['revision']):
            raise RuntimeError('inbox storage unavailable')
        return await insert(**kwargs)

    with (
        patch.object(inbox, 'insert_notifications', side_effect=fail_outcome),
        TestCase().assertRaisesRegex(RuntimeError, 'inbox storage unavailable'),
    ):
        await deliver([request, outcome])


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
            await check_rollback(inbox, inbox.deliver_dataset_events, rolled_back, rolled_back_outcome)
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


def session_headers(user, **claims):
    from open_webui.utils.auth import create_token

    token = create_token(
        {'id': user, 'session_stamp': SESSION_STAMP, 'typ': 'session', **claims},
        expires_delta=timedelta(minutes=5),
    )
    return {'Authorization': f'Bearer {token}'}


def upstream_response(method, status, data):
    method.return_value.__aenter__.return_value = SimpleNamespace(status=status, json=AsyncMock(return_value=data))


def upstream_error(method, status, code):
    upstream_response(method, status, {'error': {'code': code, 'message': f'private: {OWNER_EMAIL}'}})


async def check_catalog(client, worker, session_factory):
    import aiohttp
    import jwt
    from open_webui.models.config import Config
    from open_webui.models.tools import Tools
    from open_webui.utils import sites

    path = 'http://webui.test/api/v1/sites/catalog'
    app_id, cursor = 'abcd4567-1234-4142-8abc-123456789000', str(uuid4())
    access_path = f'{path}/access'
    open_path = f'{path}/{app_id}/open'
    details_path = f'{path}/{app_id}/details'
    members_path = f'{path}/{app_id}/members'
    revoke = {'email': OWNER_EMAIL, 'current_role': 'viewer', 'role': 'revoked', 'confirmation': True}
    request_path = f'{path}/{app_id}/request'
    entry = {'id': app_id, 'title': 'Balance snapshot'}
    headers = session_headers('app-owner')
    viewer_body = {'confirmation': True, 'role': 'viewer'}
    editor_body = {'confirmation': True, 'role': 'editor'}
    unavailable = {'detail': 'catalog_unavailable'}
    # The fixture has no access-grant row for this employee or the publisher tool.
    assert await Tools.get_tools_by_user_id('app-owner', permission='read') == []
    upstream_response(
        worker.request,
        200,
        {
            'items': [
                {
                    **entry,
                    'hidden': False,
                    'owner': OWNER_EMAIL,
                    'slug': 'balance-snapshot',
                    'url': 'https://balance-snapshot.apps.example.test/',
                    'allowed_emails': [APP_EMAIL],
                }
            ],
            'next': cursor,
            'debug': VALVES,
        },
    )
    response = await client.get(path, params={'after': cursor}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {'items': [entry], 'next': cursor}
    assert 'no-store' in response.headers['cache-control']
    method, url = worker.request.call_args.args
    options = worker.request.call_args.kwargs
    assert (method, url) == ('GET', f'{PUBLISHER}/v1/catalog')
    assert options['params']['after'] == cursor and options['params'].get('scope', 'all') == 'all'
    assert options['allow_redirects'] is False
    assert isinstance(session_factory.call_args.kwargs['cookie_jar'], aiohttp.DummyCookieJar)
    sent = options['headers']
    assert sent['Authorization'] == f'Bearer {PUBLISHER_TOKEN}'
    assert sent['CF-Access-Client-Id'] == VALVES['CF_ACCESS_CLIENT_ID']
    assert sent['CF-Access-Client-Secret'] == VALVES['CF_ACCESS_CLIENT_SECRET']
    assert 'X-Sites-Inbox-Jwt' not in sent
    claims = jwt.decode(sent['X-OpenWebUI-User-Jwt'], JWT_SECRET, algorithms=['HS256'], issuer='open-webui')
    assert claims['sub'] == 'app-owner' and claims['email'] == APP_EMAIL
    assert type(claims['iat']) is type(claims['exp']) is int and claims['exp'] - claims['iat'] == 60

    upstream_response(worker.request, 200, {'items': [{**entry, 'hidden': True}], 'next': None})
    response = await client.get(path, params={'scope': 'owned'}, headers=headers)
    assert response.status_code == 200 and response.json() == {'items': [{**entry, 'hidden': True}], 'next': None}
    assert worker.request.call_args.kwargs['params']['scope'] == 'owned'

    app_url = 'https://balance-snapshot.apps.example.test/'
    allowed = {'status': 'allowed', 'role': 'viewer', 'owner': OWNER_EMAIL, 'url': app_url, 'pending_role': 'editor'}
    viewer_pending = {'status': 'pending', 'pending_role': 'viewer'}
    editor_pending = {'status': 'pending', 'pending_role': 'editor'}
    for method, route, body, result in (
        ('GET', open_path, None, allowed),
        ('GET', open_path, None, {'status': 'restricted'}),
        ('GET', open_path, None, viewer_pending),
        ('GET', open_path, None, editor_pending),
        ('GET', details_path, None, allowed),
        ('GET', details_path, None, {**allowed, 'role': 'editor', 'pending_role': None}),
        ('GET', details_path, None, {**allowed, 'role': 'owner', 'pending_role': None}),
        ('POST', request_path, viewer_body, viewer_pending),
        ('POST', request_path, editor_body, editor_pending),
        ('POST', request_path, viewer_body, allowed),
        ('POST', f'{path}/{app_id}/visibility', {'hidden': True}, {'hidden': True}),
    ):
        upstream_response(worker.request, 200, {**result, 'source': 'private', 'allowed_emails': [APP_EMAIL]})
        response = await client.request(method, route, headers=headers, json=body)
        assert response.status_code == 200 and response.json() == result, response.text
        assert response.headers['cache-control'] == 'no-store'
        assert worker.request.call_args.args == (method, f'{PUBLISHER}/v1/catalog{route.removeprefix(path)}')
        assert worker.request.call_args.kwargs.get('json') == body

    member = {'email': OWNER_EMAIL, 'role': 'editor'}
    roster = {'owner': APP_EMAIL, 'company_wide': False, 'members': [member]}
    upstream_response(worker.request, 200, {**roster, 'members': [{**member, 'source': 'private'}], 'debug': VALVES})
    response = await client.get(members_path, headers=headers)
    assert response.json() == roster and response.headers['cache-control'] == 'no-store'
    for role in ('editor', 'revoked'):
        explicit = {**member, 'role': role}
        upstream_response(worker.request, 200, {**roster, 'company_wide': True, 'members': [explicit]})
        response = await client.get(members_path, headers=headers)
        assert response.json()['members'] == [explicit, {'email': 'other-admin@wilopocargo.id', 'role': 'viewer'}]
    for invalid in (
        {**roster, 'owner': OWNER_EMAIL},
        {**roster, 'members': [member, member]},
        {**roster, 'members': [{**member, 'email': APP_EMAIL}]},
        {**roster, 'members': [{**member, 'role': 'owner'}]},
        {**roster, 'members': [{**member, 'email': 'outside@example.org'}]},
    ):
        upstream_response(worker.request, 200, invalid)
        response = await client.get(members_path, headers=headers)
        assert response.status_code == 503 and response.json() == unavailable
    for change in (revoke, {**revoke, 'role': 'editor'}, {**revoke, 'current_role': 'editor', 'role': 'viewer'}):
        upstream_response(worker.request, 200, {'status': 'updated', 'debug': VALVES})
        response = await client.post(members_path, headers=headers, json=change)
        assert response.json() == {'status': 'updated'}
        assert worker.request.call_args.args == ('POST', f'{PUBLISHER}/v1/catalog/{app_id}/members')
        assert worker.request.call_args.kwargs['json'] == change
    for code, status in (('member_stale', 409), ('editor_limit', 422), ('viewer_limit', 422), ('exclusion_limit', 422)):
        upstream_error(worker.request, 409, code)
        response = await client.post(members_path, headers=headers, json=revoke)
        assert response.status_code == status and response.json() == {'detail': code}
    for method, body in (('GET', None), ('POST', revoke)):
        upstream_error(worker.request, 403, 'owner_required')
        response = await client.request(method, members_path, headers=session_headers('other-admin'), json=body)
        assert response.status_code == 403 and response.json() == {'detail': 'forbidden'}

    ids = [app_id, *(str(uuid4()) for _ in range(24))]
    grant = {'id': app_id, 'role': 'owner', 'url': app_url}
    viewer_grant = {'id': ids[1], 'role': 'viewer', 'url': 'https://sales-dashboard.apps.example.test/'}
    for submitted, expected_ids, grants in (
        ([app_id.upper()], [app_id], []),
        (ids, ids, [grant, viewer_grant]),
    ):
        upstream_response(
            worker.request,
            200,
            {'items': [{**item, 'owner': OWNER_EMAIL, 'source': 'private'} for item in grants], 'debug': VALVES},
        )
        response = await client.post(access_path, headers=headers, json={'ids': submitted})
        assert response.status_code == 200 and response.json() == {'items': grants}, response.text
        assert response.headers['cache-control'] == 'no-store'
        assert worker.request.call_args.args == ('POST', f'{PUBLISHER}/v1/catalog/access')
        assert worker.request.call_args.kwargs['json'] == {'ids': expected_ids}
        assert worker.request.call_args.kwargs['allow_redirects'] is False

    for method, route in (('POST', access_path), ('GET', details_path)):
        options = {'json': {'ids': [app_id]}} if method == 'POST' else {}
        upstream_response(worker.request, 200, {'items': []} if method == 'POST' else allowed)
        response = await client.request(method, route, headers=session_headers('owner'), **options)
        assert response.status_code == 200, response.text
        claims = jwt.decode(
            worker.request.call_args.kwargs['headers']['X-OpenWebUI-User-Jwt'],
            JWT_SECRET,
            algorithms=['HS256'],
            issuer='open-webui',
        )
        assert claims['email'] == OWNER_EMAIL and claims['sub'] == 'owner'

    for url in (
        app_url.rstrip('/'),
        app_url.replace('https:', 'http:'),
        app_url.replace('balance-snapshot', 'balance-snapshot-preview'),
        app_url.replace('balance-snapshot', 'publisher'),
        app_url.replace('balance-snapshot', 'a'),
        app_url.replace('balance-snapshot', 'balance.snapshot'),
        app_url.replace('apps.example.test/', 'apps.example.test.evil.example/'),
        app_url.replace('apps.example.test/', 'apps.example.test:443/'),
        app_url.replace('https://', 'https://user:pass@'),
        app_url + 'private',
        app_url + '?',
        app_url + '#',
        app_url + '?code=private-launch-ticket',
    ):
        upstream_response(worker.request, 200, {**allowed, 'url': url})
        response = await client.get(open_path, headers=headers)
        assert response.status_code == 503 and response.json() == unavailable, url

    hostile_url = 'https://balance-snapshot.apps.example.test.evil.example/'
    for method, route, body in (
        ('GET', details_path, None),
        ('POST', request_path, viewer_body),
    ):
        upstream_response(worker.request, 200, {**allowed, 'url': hostile_url})
        response = await client.request(method, route, headers=headers, json=body)
        assert response.status_code == 503 and response.json() == unavailable, response.text

    for method, route, body, blocked in (
        ('GET', open_path, None, {'status': 'restricted'}),
        ('GET', open_path, None, viewer_pending),
        ('POST', request_path, editor_body, editor_pending),
    ):
        for exposed in ({'url': app_url}, {'owner': OWNER_EMAIL}, {'url': None}, {'owner': None}):
            upstream_response(worker.request, 200, {**blocked, **exposed})
            response = await client.request(method, route, headers=headers, json=body)
            assert response.status_code == 503 and response.json() == unavailable, response.text

    for malformed in (
        {key: value for key, value in allowed.items() if key != 'role'},
        {key: value for key, value in allowed.items() if key != 'pending_role'},
        {**allowed, 'role': 'admin'},
        {**allowed, 'role': True},
        {**allowed, 'owner': 'not-an-email'},
        {**allowed, 'pending_role': 'viewer'},
        {**allowed, 'role': 'editor', 'pending_role': 'editor'},
        {'status': 'pending'},
        {**viewer_pending, 'pending_role': 'owner'},
        {**viewer_pending, 'pending_role': None},
    ):
        upstream_response(worker.request, 200, malformed)
        response = await client.get(open_path, headers=headers)
        assert response.status_code == 503 and response.json() == unavailable, (malformed, response.text)

    for blocked in ({'status': 'restricted'}, viewer_pending, editor_pending):
        upstream_response(worker.request, 200, blocked)
        response = await client.get(details_path, headers=headers)
        assert response.status_code == 503 and response.json() == unavailable, response.text
    upstream_error(worker.request, 404, 'not_found')
    response = await client.get(details_path, headers=headers)
    assert response.status_code == 404 and response.json() == {'detail': 'app_unavailable'}

    for malformed in (
        {},
        {'items': None},
        {'items': [grant, {**viewer_grant, 'url': hostile_url}]},
        {'items': [grant, {**viewer_grant, 'id': 'not-a-uuid'}]},
        {'items': [grant, {**viewer_grant, 'id': ids[2]}]},
        {'items': [grant, {**viewer_grant, 'id': app_id}]},
        {'items': [grant, {**viewer_grant, 'role': 'pending'}]},
        {'items': [grant, {key: value for key, value in viewer_grant.items() if key != 'role'}]},
    ):
        upstream_response(worker.request, 200, malformed)
        response = await client.post(access_path, headers=headers, json={'ids': ids[:2]})
        assert response.status_code == 503 and response.json() == unavailable, (malformed, response.text)

    for status, code, expected in (
        (400, 'invalid_body', 400),
        (401, 'publisher_auth_required', 503),
        (403, 'forbidden', 403),
        (404, 'not_found', 404),
        (409, 'other_conflict', 409),
        (302, 'redirect', 503),
        (500, 'internal_error', 503),
    ):
        upstream_error(worker.request, status, code)
        response = await client.get(path, headers=headers)
        assert response.status_code == expected and OWNER_EMAIL not in response.text, response.text

    for malformed in (
        {'items': [{'id': 'not-a-uuid', 'title': 'Balance snapshot'}], 'next': None},
        {'items': [{'id': app_id, 'title': 123}], 'next': None},
        {'items': [], 'next': 'not-a-uuid'},
    ):
        upstream_response(worker.request, 200, malformed)
        assert (await client.get(path, headers=headers)).status_code == 503

    worker.request.side_effect = aiohttp.ClientConnectionError(f'private: {OWNER_EMAIL}')
    response = await client.get(path, headers=headers)
    assert response.status_code == 503 and response.json() == {'detail': 'catalog_unavailable'}
    worker.request.side_effect = None

    worker.request.reset_mock()
    for method, target, kwargs in (
        ('GET', path, {'params': {'scope': 'other'}}),
        ('GET', path, {'params': {'after': 'not-a-uuid'}}),
        ('GET', f'{path}/not-a-uuid/open', {}),
        ('GET', f'{path}/not-a-uuid/details', {}),
        ('POST', request_path, {}),
        ('POST', access_path, {}),
        ('POST', f'{path}/{app_id}/visibility', {'json': {'hidden': 1}}),
        ('POST', f'{path}/{app_id}/visibility', {'json': {'hidden': True, 'owner': OWNER_EMAIL}}),
    ):
        response = await client.request(method, target, headers=headers, **kwargs)
        assert response.status_code == 400, (target, kwargs, response.text)

    for target, bodies in (
        (
            members_path,
            (
                {},
                {**revoke, 'owner': APP_EMAIL},
                {**revoke, 'role': 'owner'},
                {**revoke, 'role': 'viewer'},
                {**revoke, 'current_role': 'owner'},
                *({**revoke, 'confirmation': value} for value in ('true', 1, False)),
                *({**revoke, 'email': value} for value in (APP_EMAIL, '*@wilopocargo.id', 'other@example.org')),
            ),
        ),
        (
            request_path,
            (
                {'role': 'viewer'},
                {'confirmation': True},
                *({**viewer_body, 'confirmation': value} for value in ('true', 1, False)),
                *({**viewer_body, 'role': value} for value in ('owner', 'Editor', None, 1)),
                *({**editor_body, field: OWNER_EMAIL} for field in ('email', 'owner', 'revision', 'request_revision')),
            ),
        ),
        (
            access_path,
            (
                {},
                {'ids': []},
                {'ids': [*ids, str(uuid4())]},
                {'ids': [app_id, app_id.upper()]},
                {'ids': [app_id, 'not-a-uuid']},
                {'ids': [app_id, 123]},
                {'ids': app_id},
                {'ids': [app_id], 'email': OWNER_EMAIL},
            ),
        ),
    ):
        for body in bodies:
            response = await client.post(target, headers=headers, json=body)
            assert response.status_code == 400 and response.json() == {'detail': 'invalid_request'}, (body, response.text)

    assert (await client.post(f'{path}/decisions', headers=headers)).status_code == 404
    for method, target, body in (
        ('GET', open_path, None),
        ('POST', request_path, viewer_body),
        ('POST', f'{path}/{app_id}/visibility', {'hidden': True}),
    ):
        response = await client.request(method, target, headers={'Authorization': f'Bearer {API_KEY}'}, json=body)
        assert response.status_code == 403, response.text

    for rejected in (
        {},
        {'Authorization': f'Bearer {PUBLISHER_TOKEN}', 'X-OpenWebUI-User-Jwt': sent['X-OpenWebUI-User-Jwt']},
        {'Authorization': f'Bearer {API_KEY}'},
        {'x-test-tunnel': 'other-admin'},
        {'Cookie': 'token=' + session_headers('owner', typ='device_cookie')['Authorization'][7:]},
        session_headers('owner', typ='automation'),
        session_headers('owner', session_stamp='old'),
        session_headers('missing-user'),
        session_headers('pending'),
        session_headers('external'),
        {'x-test-user': 'owner', 'x-test-stale-email': 'former-address@wilopocargo.id'},
        {'x-test-user': 'pending', 'x-test-stale-role': 'user'},
    ):
        for method, target, body in (
            ('GET', path, None),
            ('GET', details_path, None),
            ('POST', access_path, {'ids': [app_id]}),
            ('GET', members_path, None),
            ('POST', members_path, revoke),
        ):
            response = await client.request(method, target, headers=rejected, json=body)
            assert response.status_code in {401, 403}, (target, response.text)
    for override in (
        patch.object(sites, 'PUBLISHER', ''),
        patch.object(sites, 'ENABLE_TOOLS', False),
        patch.dict(Config.DEFAULTS, {'notifications.enable': False}),
        patch.object(Tools, 'is_tool_active', AsyncMock(return_value=False)),
        patch.object(Tools, 'get_tool_valves_by_id', AsyncMock(return_value=None)),
        patch.object(
            Tools,
            'get_tool_valves_by_id',
            AsyncMock(return_value={**VALVES, 'PUBLISHER_URL': 'https://publisher.other.example.test'}),
        ),
        patch.object(Tools, 'get_tool_valves_by_id', AsyncMock(return_value={**VALVES, 'OPENWEBUI_JWT_SECRET': ''})),
    ):
        with override:
            response = await client.get(path, headers=headers)
            assert response.status_code == 503 and response.json() == {'detail': 'catalog_unavailable'}, response.text
    worker.request.assert_not_called()


async def check_app_access(client, worker, emit):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.config import Config
    from open_webui.models.notifications import Notification
    from open_webui.models.users import User
    from open_webui.utils import inbox, sites

    base = 'inbox'

    async def call(method, suffix='', user='owner', headers=None, **kwargs):
        auth = headers if headers is not None else session_headers(user)
        return await client.request(method, base + suffix, headers=auth, **kwargs)

    async def item(event, user='owner'):
        response = await call('GET', user=user)
        assert response.status_code == 200, response.text
        return next((row for row in response.json()['items'] if row['data']['revision'] == event['revision']), None)

    def decision_path(row, decision='approve'):
        return f'/{row["id"]}/app-access/{decision}'

    request = app_requested()
    del request['requested_role']  # A pre-role Worker event.
    malformed = [
        app_requested(slug='balance-preview'),
        app_requested(title='é' * 81),
        app_requested(request_revision=str(uuid4())),
        app_requested(event='approved'),
        app_requested(event='superseded'),
        app_requested(requester='*'),
        app_requested(requested_role='owner'),
        app_requested(requested_role=None),
        app_requested(extra='unexpected'),
        app_requested(revision='not-a-uuid'),
    ]
    assert await inbox.deliver_app_access_events(malformed) == []
    emit.assert_not_awaited()

    # A lost acknowledgement replays the same request from the Worker.
    missing = app_requested(owner='no-employee@wilopocargo.id')
    pending_owner = app_requested(owner='pending@wilopocargo.id')
    upstream_response(worker.get, 200, {'events': [request, missing, pending_owner, request]})
    upstream_response(worker.post, 503, {})
    with TestCase().assertRaises(RuntimeError):
        await sites.sync_app_access_events(worker)
    row = await item(request)
    assert row is not None
    assert (await call('GET', '/count')).json() == {'count': 1}
    assert row['event_type'] == 'app_access.requested'
    assert row['object_type'] == 'app_access' and row['object_id'] == request['request_revision']
    assert row['resource_id'] is None and row['resource_type'] is None
    assert row['data'] == {
        **{key: request[key] for key in ('title', 'slug', 'revision', 'requester')},
        'status': 'pending',
        'requested_role': 'viewer',
    }
    async with get_async_db_context() as db:
        stored = await db.get(Notification, row['id'])
        stored.data = {key: value for key, value in stored.data.items() if key != 'requested_role'}
        await db.commit()
    assert (await item(request))['data'] == row['data']
    upstream_response(worker.post, 200, {'ok': True})
    await sites.sync_app_access_events(worker)
    assert worker.post.call_args.kwargs['json'] == {
        'revisions': [request['revision'], missing['revision'], pending_owner['revision']]
    }
    assert (await call('GET', '/count')).json() == {'count': 1}
    assert [event.kwargs['room'] for event in emit.await_args_list] == ['user:owner']

    path = decision_path(row)
    for user in ('app-owner', 'other-admin'):
        assert (await call('GET', user=user)).json()['items'] == []
        assert (await call('GET', '/count', user)).json() == {'count': 0}
        assert (await call('POST', '/open', user)).json()['acknowledged_count'] == 0
        assert (await call('PATCH', f'/{row["id"]}', user)).status_code == 404
        assert (await call('POST', path, user)).status_code == 404
    assert (await call('POST', path, headers={})).status_code == 401
    for headers in (
        {'Authorization': f'Bearer {API_KEY}'},
        {'x-test-tunnel': 'owner'},
        {'x-test-user': 'owner', 'x-test-token': 'device_cookie'},
    ):
        assert (await call('POST', path, headers=headers)).status_code == 403
    with patch.dict(Config.DEFAULTS, {'notifications.enable': False}):
        assert (await call('POST', path)).status_code == 404
    worker.request.assert_not_called()
    assert (await call('PATCH', f'/{row["id"]}')).status_code == 200

    for status, code, expected, detail in (
        (409, 'viewer_limit', 422, 'viewer_limit'),
        (409, 'other_conflict', 409, 'catalog_conflict'),
        (500, 'internal_error', 503, 'catalog_unavailable'),
    ):
        upstream_error(worker.request, status, code)
        response = await call('POST', path)
        assert response.status_code == expected and response.json() == {'detail': detail}, response.text
        assert (await item(request))['data']['status'] == 'pending'

    upstream_response(worker.request, 200, {'status': 'approved'})
    response = await call(
        'POST',
        path,
        json={'requester': OWNER_EMAIL, 'slug': 'unrelated', 'request_revision': str(uuid4()), 'role': 'editor'},
    )
    assert response.status_code == 200 and response.json() == {'status': 'approved'}, response.text
    assert worker.request.call_args.args == ('POST', f'{PUBLISHER}/v1/catalog/decisions')
    assert worker.request.call_args.kwargs['json'] == {
        'slug': request['slug'],
        'request_revision': request['request_revision'],
        'decision': 'approve',
        'confirmation': True,
    }
    worker.request.reset_mock()
    response = await call('POST', path)
    assert response.status_code == 409 and response.json() == {'detail': 'request_stale'}
    worker.request.assert_not_called()
    assert (await item(request))['data']['status'] == 'approved'

    editor = app_requested(requested_role='editor')
    retry, stale = app_requested(requested_role='editor'), app_requested()
    approved = outcome(request, 'approved')
    assert await inbox.deliver_app_access_events([approved, retry, stale]) == [
        event['revision'] for event in (approved, retry, stale)
    ]
    await inbox.deliver_app_access_events([approved, request])
    [requester_row] = (await call('GET', user='app-owner')).json()['items']
    assert requester_row['event_type'] == 'app_access.approved'
    assert requester_row['data'] == {
        **{key: approved[key] for key in ('title', 'slug', 'revision')},
        'status': 'approved',
        'requested_role': 'viewer',
    }
    assert (await call('POST', decision_path(requester_row), 'app-owner')).status_code == 404

    assert await inbox.deliver_app_access_events([editor]) == [editor['revision']]
    editor_row = await item(editor)
    assert editor_row['data']['requested_role'] == 'editor'
    editor_path = decision_path(editor_row)
    upstream_error(worker.request, 409, 'editor_limit')
    response = await call('POST', editor_path)
    assert response.status_code == 422 and response.json() == {'detail': 'editor_limit'}, response.text
    assert (await item(editor))['data']['status'] == 'pending'
    upstream_response(worker.request, 200, {'status': 'approved'})
    response = await call('POST', editor_path, json={'role': 'viewer', 'requester': OWNER_EMAIL})
    assert response.status_code == 200 and response.json() == {'status': 'approved'}, response.text
    assert worker.request.call_args.kwargs['json'] == {
        'slug': editor['slug'],
        'request_revision': editor['revision'],
        'decision': 'approve',
        'confirmation': True,
    }
    assert (await item(editor))['data']['status'] == 'approved'
    editor_approved = outcome(editor, 'approved')
    assert await inbox.deliver_app_access_events([editor_approved]) == [editor_approved['revision']]
    assert (await item(editor_approved, 'app-owner'))['data'] == {
        'title': editor['title'],
        'slug': editor['slug'],
        'revision': editor_approved['revision'],
        'status': 'approved',
        'requested_role': 'editor',
    }

    upstream_response(worker.request, 200, {'status': 'rejected'})
    retry_path = decision_path(await item(retry), 'reject')
    assert (await call('POST', retry_path)).json() == {'status': 'rejected'}
    assert worker.request.call_args.kwargs['json']['decision'] == 'reject'
    assert (await item(retry))['data']['status'] == 'rejected'
    rejected = outcome(retry, 'rejected')
    assert await inbox.deliver_app_access_events([rejected]) == [rejected['revision']]
    assert (await item(rejected, 'app-owner'))['data'] == {
        'title': retry['title'],
        'revision': rejected['revision'],
        'status': 'rejected',
        'requested_role': 'editor',
    }

    requester_rows = (await call('GET', user='app-owner')).json()['items']
    for old_role, new_role, deliver_old_first in (('viewer', 'editor', True), ('editor', 'viewer', False)):
        old = app_requested(requested_role=old_role)
        replacement = app_requested(requested_role=new_role)
        superseded = outcome(old, 'superseded')
        old_id = None
        if deliver_old_first:
            assert await inbox.deliver_app_access_events([old]) == [old['revision']]
            old_id = (await item(old))['id']
        emit.reset_mock()
        assert await inbox.deliver_app_access_events([superseded, replacement, superseded]) == [
            superseded['revision'],
            replacement['revision'],
        ]
        old_row, new_row = await item(old), await item(replacement)
        if old_id is not None:
            assert old_row['id'] == old_id
        assert old_row['object_id'] == old['revision'] and old_row['event_type'] == 'app_access.requested'
        assert old_row['data'] == {
            **{key: old[key] for key in ('title', 'slug', 'revision', 'requester', 'requested_role')},
            'status': 'stale',
        }
        assert new_row['data']['status'] == 'pending' and new_row['data']['requested_role'] == new_role
        assert [event.kwargs['room'] for event in emit.await_args_list] == ['user:owner']

        emit.reset_mock()
        assert await inbox.deliver_app_access_events([old, superseded, replacement]) == [
            old['revision'],
            superseded['revision'],
            replacement['revision'],
        ]
        emit.assert_not_awaited()
        rows = (await call('GET')).json()['items']
        assert [row for row in rows if row['object_id'] == old['revision']] == [old_row]
        assert [row for row in rows if row['object_id'] == replacement['revision']] == [new_row]
        worker.request.reset_mock()
        response = await call('POST', decision_path(old_row))
        assert response.status_code == 409 and response.json() == {'detail': 'request_stale'}, response.text
        worker.request.assert_not_called()

    terminal_supersessions = [outcome(row, 'superseded') for row in (editor, retry)]
    assert await inbox.deliver_app_access_events(terminal_supersessions) == [
        event['revision'] for event in terminal_supersessions
    ]
    emit.assert_not_awaited()
    assert (await item(editor))['data']['status'] == 'approved'
    assert (await item(retry))['data']['status'] == 'rejected'
    assert (await call('GET', user='app-owner')).json()['items'] == requester_rows

    upstream_error(worker.request, 409, 'request_stale')
    stale_path = decision_path(await item(stale))
    assert (await call('POST', stale_path)).status_code == 409
    assert (await item(stale))['data']['status'] == 'stale'
    stale_outcome = outcome(stale, 'approved')
    await inbox.deliver_app_access_events([stale_outcome, stale, stale_outcome])
    assert (await item(stale))['data']['status'] == 'approved'

    late = app_requested()
    late_outcome = outcome(late, 'rejected')
    assert await inbox.deliver_app_access_events([late_outcome, late]) == [late_outcome['revision'], late['revision']]
    assert await item(late) is None

    rolled_back = app_requested()
    rolled_back_outcome = outcome(rolled_back, 'rejected')
    emit.reset_mock()
    await check_rollback(inbox, inbox.deliver_app_access_events, rolled_back, rolled_back_outcome)
    emit.assert_not_awaited()
    assert await item(rolled_back) is None and await item(rolled_back_outcome, 'app-owner') is None
    assert await inbox.deliver_app_access_events([rolled_back, rolled_back_outcome]) == [
        rolled_back['revision'],
        rolled_back_outcome['revision'],
    ]
    assert (await item(rolled_back))['data']['status'] == 'rejected'

    same_revision = requested(revision=late['revision'], request_revision=late['revision'])
    assert await inbox.deliver_dataset_events([same_revision]) == [late['revision']]
    await inbox.deliver_app_access_events([late_outcome])
    dataset_row = await item(same_revision)
    assert dataset_row['event_type'] == 'dataset.requested' and dataset_row['data']['status'] == 'pending'
    assert 'requested_role' not in dataset_row['data']

    reassigned = app_requested()
    await inbox.deliver_app_access_events([reassigned])
    old_row = await item(reassigned)
    async with get_async_db_context() as db:
        owner = await db.get(User, 'owner')
        owner.role = 'pending'
        await db.commit()
    worker.request.reset_mock()
    stale_role = {'x-test-user': 'owner', 'x-test-stale-role': 'user'}
    assert (await call('GET', headers=stale_role)).json()['items'] == []
    assert (await call('GET', '/count', headers=stale_role)).json() == {'count': 0}
    assert (await call('POST', '/open', headers=stale_role)).json()['items'] == []
    assert (await call('PATCH', f'/{old_row["id"]}', headers=stale_role)).status_code == 404
    assert (await call('POST', decision_path(old_row), headers=stale_role)).status_code in {403, 404}

    async with get_async_db_context() as db:
        owner = await db.get(User, 'owner')
        owner.role = 'user'
        owner.email = 'new-owner@wilopocargo.id'
        await db.commit()
        replacement = await db.get(User, 'other-admin')
        replacement.email = OWNER_EMAIL
        await db.commit()
    emit.reset_mock()
    assert await inbox.deliver_app_access_events([reassigned]) == [reassigned['revision']]
    emit.assert_not_awaited()
    assert (await call('GET', user='other-admin')).json()['items'] == []
    assert (await call('POST', decision_path(old_row), 'other-admin')).status_code == 404
    for headers in (session_headers('owner'), {'x-test-user': 'owner', 'x-test-stale-email': OWNER_EMAIL}):
        assert (await call('GET', headers=headers)).json()['items'] == []
        assert (await call('GET', '/count', headers=headers)).json() == {'count': 0}
        assert (await call('POST', '/open', headers=headers)).json()['items'] == []
        assert (await call('PATCH', f'/{old_row["id"]}', headers=headers)).status_code == 404
        assert (await call('POST', decision_path(old_row), headers=headers)).status_code in {403, 404}
    worker.request.assert_not_called()


async def _check_app_access():
    from open_webui.socket.main import sio
    from open_webui.utils import sites

    worker = MagicMock()
    async with inbox_fixture() as client:
        with (
            patch.object(sites.aiohttp, 'ClientSession') as session,
            patch.object(sio, 'emit', new_callable=AsyncMock) as emit,
        ):
            session.return_value.__aenter__.return_value = worker
            await check_catalog(client, worker, session)
            await check_app_access(client, worker, emit)


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='sites-inbox-test-') as directory:
        configure_fixture(directory)
        asyncio.run(_check_app_access() if sys.argv[1:] == ['app_access'] else _check())
