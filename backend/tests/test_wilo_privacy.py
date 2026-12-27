"""Exercise Wilo privacy through the HTTP routes, with a disposable SQLite database and no lifespan."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


API = '/api/v1'
CHATS = API + '/chats'
ANALYTICS = API + '/analytics'
FEEDBACK = API + '/evaluations/feedback'
RAW_EXPORT = API + '/utils/db/download'
OWNER, ADMIN, OTHER = 'alice', 'admin', 'bob'
ORDINARY = 'ordinary-chat'
FOLDER = 'shared-folder'
SHARE = 'legacy-wilo-share'
MESSAGE = 'reply'
SECRET = 'Private Wilo fixture text'
ORDINARY_CONTENT = 'Ordinary chat fixture text'
VIEW = {'state': {
    'schemaVersion': 1,
    'selectedMachineId': None,
    'panels': {
        'tabs': [], 'activeId': '', 'history': [], 'activeGroupId': 'main',
        'groups': [{'id': 'main', 'tabIds': [], 'activeId': ''}],
        'layout': {'type': 'group', 'groupId': 'main'},
    },
}}


def test_wilo_privacy():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def _direct_requests(private_id):
    path = f'{CHATS}/{private_id}'
    message = f'{path}/messages/{MESSAGE}'
    return [
        ('GET', path, None),
        ('POST', path, {'chat': {'models': ['ordinary-model']}}),
        ('DELETE', path, None),
        ('GET', f'{path}/search/snippet?text=Private', None),
        ('POST', f'{path}/compact', {}),
        ('PATCH', f'{path}/params', {'temperature': 1}),
        ('POST', f'{path}/messages', {'messages': {'new': {'role': 'user', 'content': 'Changed'}}}),
        ('POST', message, {'content': 'Changed'}),
        ('DELETE', message, None),
        ('POST', f'{message}/event', {'type': 'status', 'data': {'done': True}}),
        ('POST', f'{message}/resolve', {'call_id': 'fixture-tool', 'action': 'reject'}),
        ('GET', f'{path}/pinned', None),
        ('POST', f'{path}/pin', None),
        ('POST', f'{path}/unread', None),
        ('POST', f'{path}/archive', None),
        ('POST', f'{path}/fork', {'message_id': MESSAGE}),
        ('POST', f'{path}/clone', {}),
        ('POST', f'{path}/clone/shared', None),
        ('POST', f'{CHATS}/{SHARE}/clone/shared', None),
        ('POST', f'{CHATS}/{SHARE}/fork', {'message_id': MESSAGE}),
        ('POST', f'{path}/share', None),
        ('DELETE', f'{path}/share', None),
        ('GET', f'{CHATS}/share/{private_id}', None),
        ('GET', f'{CHATS}/share/{SHARE}', None),
        ('GET', f'{CHATS}/shared/{private_id}/access', None),
        ('POST', f'{CHATS}/shared/{private_id}/access/update', {'access_grants': []}),
        ('POST', f'{path}/folder', {'folder_id': None}),
        ('GET', f'{path}/tags', None),
        ('POST', f'{path}/tags', {'name': 'fixture'}),
        ('DELETE', f'{path}/tags', {'name': 'fixture'}),
        ('PATCH', f'{path}/tags', {'name': 'fixture', 'color': 'red'}),
        ('GET', f'{CHATS}/stats/export/{private_id}', None),
        ('GET', f'{path}/token-usage', None),
        ('GET', f'{path}/children', None),
        ('GET', f'{path}/view', None),
        ('POST', f'{path}/view', VIEW),
        ('GET', f'{path}/runs', None),
        ('POST', f'{path}/runs/cancel', None),
        ('POST', f'{path}/runs/resume', {'session_id': 'fixture'}),
        ('PATCH', f'{API}/folders/{FOLDER}/chats/{private_id}/status', {'status': None}),
        ('PATCH', f'{API}/folders/{FOLDER}/chats/{private_id}/priority', {'priority': 'high'}),
        ('GET', f'{ANALYTICS}/messages?chat_id={private_id}', None),
        ('GET', f'{ANALYTICS}/sessions/{private_id}', None),
        ('GET', f'{ANALYTICS}/sessions/{private_id}/trace', None),
        ('GET', f'{ANALYTICS}/sessions/{private_id}/messages/{private_id}-{MESSAGE}/events', None),
        ('POST', '/api/chat/completions', {'chat_id': private_id, 'model': 'ordinary-model'}),
        ('POST', '/api/chat/completed', {'chat_id': private_id}),
        ('POST', '/api/chat/actions/fixture', {'chat_id': private_id}),
    ]


async def _check_files(request, private_id):
    async def upload(name, chat_id):
        response = await request(
            'POST', f'{API}/files/?process=false', OWNER,
            files={'file': (name, SECRET.encode())}, data={'metadata': json.dumps({'chat_id': chat_id})},
        )
        return response.json()['id']

    private, ordinary = await upload('private.txt', private_id), await upload('ordinary.txt', ORDINARY)

    async def verify():
        for url in (f'{API}/files/', f'{API}/files/search?filename=*'):
            for user, expected in ((ADMIN, {ordinary}), (OWNER, {private, ordinary})):
                response = (await request('GET', url, user)).json()
                rows = response['items'] if isinstance(response, dict) else response
                assert {row['id'] for row in rows} == expected, (url, user)
        for user, total in ((ADMIN, 1), (OWNER, 2)):
            assert (await request('GET', f'{API}/files/count', user)).json() == total, user
        path = f'{API}/files/{private}'
        for method, url, body in (
            ('GET', path, None), ('GET', f'{path}/process/status', None), ('GET', f'{path}/data/content', None),
            ('POST', f'{path}/data/content/update', {'content': 'Changed'}), ('GET', f'{path}/content', None),
            ('GET', f'{path}/content/html', None), ('GET', f'{path}/content/private.txt', None),
            ('POST', f'{path}/rename', {'filename': 'changed.txt'}), ('DELETE', path, None),
        ):
            await request(method, url, expected=404, body=body)
        assert (await request('GET', f'{path}/content', OWNER)).text == SECRET
        assert (await request('GET', f'{API}/files/{ordinary}/content')).text == SECRET

    await verify()
    return verify


async def _check_chat_search(user, private_id):
    """The AI in a normal chat must not copy Wilo text to where admins can read it."""
    from types import SimpleNamespace

    from open_webui.tools.builtin import search_chats, view_chat

    for chat_id, visible in ((ORDINARY, False), (private_id, True)):
        context = {
            '__request__': SimpleNamespace(state=SimpleNamespace(metadata={'chat_id': chat_id})),
            '__user__': user.model_dump(),
        }
        assert (private_id in await search_chats(SECRET, **context)) is visible
        assert (SECRET in await view_chat(private_id, **context)) is visible


async def _check_logins(request):
    from open_webui.models.oauth_sessions import OAuthSessions

    await OAuthSessions.create_session(OWNER, 'mcp:gmail', {'refresh_token': SECRET, 'expires_at': 9999999999})
    response = await request('GET', f'{API}/users/{OWNER}/oauth/sessions')
    assert [row['provider'] for row in response.json()] == ['mcp:gmail']
    assert SECRET not in response.text


async def _check_feedback(request, private_id):
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.wilo import WiloBlocker, WiloItem, WiloNumber, WiloTip, delete_wilo_work

    ordinary = (await request('POST', FEEDBACK, OWNER, body={
        'type': 'rating', 'meta': {'chat_id': ORDINARY},
    })).json()['id']
    # The new record intentionally does not repeat the Wilo marker in its snapshot.
    new = (await request('POST', FEEDBACK, OWNER, body={
        'type': 'rating', 'meta': {'chat_id': private_id},
        'snapshot': {'chat': {'id': private_id, 'text': SECRET}},
    })).json()['id']

    async def verify():
        url = f'{FEEDBACK}/{new}'
        for method, body in [('GET', None), ('POST', {'type': 'rating'}), ('DELETE', None)]:
            await request(method, url, expected=404, body=body)
        assert SECRET in (await request('GET', url, OWNER)).text
        for endpoint in ('all/ids', 'all/export', 'list'):
            response = (await request('GET', f'{FEEDBACK}s/{endpoint}')).json()
            rows = response['items'] if endpoint == 'list' else response
            assert [record['id'] for record in rows] == [ordinary], (endpoint, response)
            if endpoint == 'list':
                assert response['total'] == 1

    await verify()
    # The owner can edit the rating without making the snapshot public.
    await request('POST', f'{FEEDBACK}/{new}', OWNER, body={'type': 'rating', 'meta': {'note': 'edited'}})
    # Chat deletion leaves feedback snapshots behind.
    assert (await request('DELETE', f'{CHATS}/{private_id}', OWNER)).json() is True
    await verify()
    await request('GET', RAW_EXPORT, expected=403)
    assert (await request('DELETE', f'{FEEDBACK}s/all')).json() is True
    await request('GET', f'{FEEDBACK}/{ordinary}', expected=404)
    assert SECRET in (await request('GET', f'{FEEDBACK}/{new}', OWNER)).text
    await request('DELETE', f'{FEEDBACK}/{new}', OWNER)
    # Saved V3 requests, blockers and drafts stay private too, also after their chat is gone.
    for saved in (
        WiloItem(
            id='request', user_id=OWNER, source_key='v3_task:1', title=SECRET, data={}, status='open',
            started_at=1, first_seen_at=1, last_seen_at=1,
        ),
        WiloBlocker(id='blocker', author_id=OWNER, reason='other', text=SECRET, status='shared', shared_at=1),
        WiloTip(id='draft', author_id=OWNER, text=SECRET, created_at=1),
    ):
        async with get_async_db_context() as db:
            db.add(saved)
            await db.commit()
        await request('GET', RAW_EXPORT, expected=403)
        async with get_async_db_context() as db:
            await delete_wilo_work(OWNER, db)
            await db.commit()
    # A number target belongs to a team, so it stays when the account of whoever set it goes.
    async with get_async_db_context() as db:
        db.add(number := WiloNumber(
            id='number', team_id='team', name=SECRET, source={}, unit='IDR', at_least=False, goal='1', period='month',
            starts_on='2027-01-01', set_by=OWNER, set_at=1, readings={}, partial=False, next_read_at=1,
        ))
        await db.commit()
        await request('GET', RAW_EXPORT, expected=403)
        await db.delete(number)
        await db.commit()
    exported = (await request('GET', RAW_EXPORT)).content
    assert exported.startswith(b'SQLite format 3\0') and SECRET.encode() not in exported


async def _check():
    import httpx
    from fastapi import HTTPException, Request

    from open_webui.internal.db import Base, async_engine, get_async_db_context
    from open_webui.main import app
    from open_webui.models.access_grants import AccessGrants
    from open_webui.models.chat_messages import ChatMessage
    from open_webui.models.chats import Chat, ChatForm, Chats
    from open_webui.models.config import Config
    from open_webui.models.folders import Folder
    from open_webui.models.shared_chats import SharedChat
    from open_webui.models.tags import Tags
    from open_webui.models.users import User, UserModel
    from open_webui.retrieval.utils import get_sources_from_items
    from open_webui.routers import chats, templates
    from open_webui.routers.search import search_workspace
    from open_webui.runs import cleanup_run, create_run
    from open_webui.utils.auth import get_current_user, get_verified_user
    from open_webui.utils.inbox import resource_queries

    users = {
        id: UserModel(
            id=id, name=id, email=f'{id}@example.test', role='admin' if id == ADMIN else 'user',
            last_active_at=1, updated_at=1, created_at=1,
        )
        for id in (OWNER, ADMIN, OTHER)
    }

    def optional_user(request: Request):
        return users.get(request.headers.get('x-test-user'))

    def authenticated(request: Request):
        if (user := optional_user(request)) is None:
            raise HTTPException(401)
        request.state.auth_type, request.state.claims = 'jwt', {}
        return user

    app.dependency_overrides[get_current_user] = authenticated
    app.dependency_overrides[get_verified_user] = authenticated
    app.dependency_overrides[chats.get_optional_verified_user] = optional_user
    app.state.redis = None

    def reply(chat_id, text, timestamp):
        return ChatMessage(
            id=f'{chat_id}-{MESSAGE}', chat_id=chat_id, user_id=OWNER, role='assistant', content=text,
            model_id='fixture-model', done=True, usage={'input_tokens': 1, 'output_tokens': 2, 'total_tokens': 3},
            output=[{'type': 'function_call', 'call_id': 'fixture-tool', 'status': 'completed'}],
            created_at=timestamp, updated_at=timestamp,
        )

    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await Config.upsert({'folders.enable': True, 'user.permissions': {'chat': {'delete': True, 'share': True, 'import': True}}})
    async with get_async_db_context() as db:
        for user in users.values():
            db.add(User(id=user.id, name=user.name, email=user.email, role=user.role,
                        last_active_at=1, updated_at=1, created_at=1))
        db.add(Folder(id=FOLDER, user_id=OWNER, name='Shared folder', created_at=1, updated_at=1))
        db.add(Chat(id=ORDINARY, user_id=OWNER, title='Ordinary chat', chat={}, current_message_id=MESSAGE,
                    folder_id=FOLDER, meta={}, created_at=1, updated_at=1, tracks_task_usage=True))
        await db.flush()
        db.add(reply(ORDINARY, ORDINARY_CONTENT, 1))
        await db.commit()

    with (
        patch.object(chats, 'get_available_wilo_model', return_value={'id': 'wilo'}),
        patch('open_webui.events.EVENT_SINKS', []),
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://webui.test') as client:
            async def request(method, path, user=ADMIN, *, expected=200, body=None, **kwargs):
                response = await client.request(
                    method, path, headers={'x-test-user': user} if user else {}, json=body, **kwargs
                )
                assert response.status_code == expected, (method, path, response.status_code, response.text)
                if expected == 404:
                    assert response.json()['detail'] != 'Not Found', (method, path, 'route missing')
                return response

            assert (await request('GET', RAW_EXPORT)).content.startswith(b'SQLite format 3\0')
            private_id = (await request('POST', f'{CHATS}/wilo', OWNER)).json()['id']
            child = await Chats.insert_new_chat(
                'wilo-child', OWNER, ChatForm(chat={'title': 'Private follow-up'}),
                internal_meta={'internal': True, 'type': 'subagent', 'parent_chat_id': private_id, 'wilo_private': True},
            )
            path = f'{CHATS}/{private_id}'
            async with get_async_db_context() as db:
                # Stored links and folders cannot override privacy, even for old rows.
                row = await db.get(Chat, private_id)
                row.current_message_id = MESSAGE
                row.share_id = SHARE
                row.folder_id = FOLDER
                db.add(reply(private_id, SECRET, 2))
                db.add(SharedChat(id=SHARE, chat_id=private_id, user_id=ADMIN, title='Private snapshot',
                                  chat={'share_mode': 'continue', 'history': {'currentId': MESSAGE, 'messages': {}}},
                                  created_at=1, updated_at=1))
                await db.commit()
            admin_grant = {'principal_type': 'user', 'principal_id': ADMIN, 'permission': 'read'}
            await AccessGrants.set_access_grants('shared_chat', private_id, [admin_grant])
            await AccessGrants.set_access_grants('folder', FOLDER, [admin_grant])
            await Tags.add_tag_to_resource('chat', ORDINARY, 'ordinary', OWNER)
            await Tags.add_tag_to_resource('chat', private_id, 'fixture', OWNER)

            for method, url, body in _direct_requests(private_id):
                await request(method, url, expected=404, body=body)
            await request('POST', f'{path}/clone', OWNER, expected=403, body={})
            await request('POST', f'{path}/fork', OWNER, expected=403, body={'message_id': MESSAGE})
            await request('POST', f'{path}/clone', OTHER, expected=404, body={})
            await request('POST', f'{path}/fork', OTHER, expected=404, body={'message_id': MESSAGE})
            await request('POST', f'{CHATS}/{child.id}/fork', OWNER, expected=403, body={'message_id': MESSAGE})
            await request('GET', f'{CHATS}/{child.id}', expected=404)
            await request('GET', path, OTHER, expected=404)
            await request('GET', f'{CHATS}/share/{SHARE}', None, expected=404)
            await request('GET', f'{CHATS}/{ORDINARY}', OTHER, expected=404)

            assert [row['id'] for row in (await request('GET', f'{CHATS}/list/user/{OWNER}')).json()] == [ORDINARY]
            assert [row['id'] for row in (await request('GET', f'{CHATS}/all/db')).json()] == [ORDINARY]
            assert (await request('GET', f'{CHATS}/shared')).json() == []
            await request('DELETE', f'{CHATS}/share/all')
            async with get_async_db_context() as db:
                assert await db.get(SharedChat, SHARE) is not None
                search = await search_workspace(db, users[ADMIN], query='fixture', kind='chat', enabled=('chat',))
                assert [item.id for item in search.items] == [f'chat:{ORDINARY}'], search
            for suffix in ('', '&workspace=true'):
                folder = (await request('GET', f'{API}/folders/{FOLDER}/shared/chats?page=1{suffix}')).json()
                assert folder['total'] == 1 and [row['id'] for row in folder['chats']] == [ORDINARY]
            for key, value in (('user_id', OWNER), ('model_id', 'fixture-model')):
                messages = (await request('GET', f'{ANALYTICS}/messages?{key}={value}&limit=1')).json()
                assert [msg['chat_id'] for msg in messages] == [ORDINARY]
            model_chats = (await request('GET', f'{ANALYTICS}/models/fixture-model/chats?limit=1')).json()
            assert model_chats['total'] == 1 and model_chats['chats'][0]['chat_id'] == ORDINARY
            overview = (await request('GET', f'{ANALYTICS}/models/fixture-model/overview?days=0')).json()
            assert overview['tags'] == [{'tag': 'ordinary', 'count': 1}]
            sessions = (await request('GET', f'{ANALYTICS}/sessions?limit=1&include_summary=true')).json()
            assert sessions['overview']['sessions'] == 1 and sessions['items'][0]['id'] == ORDINARY
            await request('GET', RAW_EXPORT, expected=403)
            instances = [{'context_id': f'chat:{id}'} for id in (private_id, ORDINARY)]
            with (
                patch.object(templates, 'template_connection', return_value=({}, {'id': 'fixture'})),
                patch.object(templates, 'server_request', return_value=instances),
                patch('open_webui.utils.machines.ENABLE_TOOL_SERVERS', True),
            ):
                machine = f'{API}/machines/templates/fixture'
                visible = (await request('GET', f'{machine}/instances')).json()
                assert [row['context_id'] for row in visible] == [f'chat:{ORDINARY}']
                await request('GET', f'{machine}/instance?chat_id={private_id}', expected=404)
                for method, action in (
                    ('POST', 'start'), ('POST', 'stop'), ('POST', 'reset'), ('POST', 'restart'), ('DELETE', 'instance'),
                ):
                    await request(method, f'{machine}/{action}', expected=404, body={'chat_id': private_id})

            async with get_async_db_context() as db:
                query = resource_queries(users[ADMIN], [], {})['chat']
                assert list(await db.scalars(query)) == [ORDINARY]
            sources = await get_sources_from_items(
                None, [{'type': 'chat', 'id': id} for id in (private_id, ORDINARY)], [], None, 0, None, 0, 0, 0,
                False, user=users[ADMIN],
            )
            assert [source['source']['id'] for source in sources] == [ORDINARY]

            run_gate = asyncio.Event()
            run_ids_and_tasks = [await create_run(None, run_gate.wait(), id=id) for id in (private_id, ORDINARY)]
            (private_run, private_task), (ordinary_run, _) = run_ids_and_tasks
            try:
                assert (await request('GET', f'{API}/runs')).json() == {'runs': [ordinary_run]}
                await request('POST', f'{API}/runs/{private_run}/cancel', expected=404)
                assert not private_task.done()
                assert (await request('GET', f'{path}/runs', OWNER)).json() == {'run_ids': [private_run]}
                assert (await request('POST', f'{API}/runs/{ordinary_run}/cancel')).json()['status'] is True
            finally:
                run_gate.set()
                await asyncio.gather(*(task for _, task in run_ids_and_tasks), return_exceptions=True)
                for (run_id, _), id in zip(run_ids_and_tasks, (private_id, ORDINARY)):
                    await cleanup_run(None, run_id, id)

            ordinary = (await request('GET', f'{CHATS}/{ORDINARY}')).json()
            assert ordinary['write_access'] is False and ORDINARY_CONTENT in str(ordinary)
            assert ORDINARY_CONTENT in (await request('GET', f'{CHATS}/share/{ORDINARY}')).text
            assert (await request('GET', f'{CHATS}/{ORDINARY}/token-usage')).json()['total_tokens'] == 3
            assert (await request('GET', f'{CHATS}/stats/export/{ORDINARY}')).json()['id'] == ORDINARY
            assert ORDINARY_CONTENT in (await request('GET', f'{ANALYTICS}/messages?chat_id={ORDINARY}')).text
            await request('POST', f'{path}/view', OWNER, body=VIEW)
            assert (await request('GET', f'{path}/view', OWNER)).json()['state'] == VIEW['state']
            assert (await request('GET', f'{path}/token-usage', OWNER)).json()['total_tokens'] == 3
            export = (await request('GET', f'{CHATS}/all', OWNER)).text
            assert SECRET in export and ORDINARY_CONTENT in export
            assert [row['id'] for row in (await request('GET', f'{path}/children', OWNER)).json()] == [child.id]
            await request('POST', f'{path}/messages/{MESSAGE}', OWNER, body={'content': SECRET + ' (owner edit)'})
            await request('POST', f'{path}/share', OWNER, expected=403)
            detail_response = await request('GET', path, OWNER)
            detail = detail_response.json()
            assert detail['write_access'] is True
            assert detail['chat']['history']['messages'][MESSAGE]['content'] == SECRET + ' (owner edit)'
            await _check_logins(request)
            await _check_chat_search(users[OWNER], private_id)
            files_are_private = await _check_files(request, private_id)
            await _check_feedback(request, private_id)
            await files_are_private()  # The chat is deleted by now.

            # Admins can clone ordinary chats by ID through the shared route, but not their own Wilo.
            admin_id = (await request('POST', f'{CHATS}/wilo', ADMIN)).json()['id']
            await request('POST', f'{CHATS}/{admin_id}/clone/shared', ADMIN, expected=403)
            for action, body in (('clone', {}), ('fork', {'message_id': MESSAGE})):
                copy = (await request('POST', f'{CHATS}/{ORDINARY}/{action}', OWNER, body=body)).json()
                assert copy['user_id'] == OWNER and copy['id'] != ORDINARY
                assert ORDINARY_CONTENT in (await request('GET', f'{CHATS}/{copy["id"]}', OWNER)).text

    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-privacy-') as directory:
        static_dir = Path(directory) / 'static'
        static_dir.mkdir()
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(static_dir), 'FRONTEND_BUILD_DIR': str(Path(directory) / 'build'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(),
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'LICENSE_BLOB_PATH': '', 'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true',
            'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false', 'ENABLE_OTEL': 'false', 'REDIS_URL': '',
            'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '',
            'ENABLE_ADMIN_CHAT_ACCESS': 'true', 'ENABLE_ADMIN_EXPORT': 'true', 'ENABLE_ADMIN_ANALYTICS': 'true',
        })
        asyncio.run(_check())
