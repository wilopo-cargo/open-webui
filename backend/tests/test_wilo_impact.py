"""Wilo impact through its HTTP endpoints and migration, using only disposable SQLite data."""

import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = '/wilo/impact'
NOW = 1_800_000_000
STAFF = ('a', 'b', 'c', 'd', 'e', 'f')
USERS = (*STAFF, 'lead', 'other-lead', 'head', 'author', 'outsider', 'admin', 'off')
PRIVATE = 'private conversation fixture'
MEASURE = {'without_minutes': 12, 'with_minutes': 8, 'verification_minutes': 9}


def test_wilo_impact():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():  # noqa: C901
    import httpx
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from fastapi import FastAPI, HTTPException, Request
    from open_webui.internal.db import Base, async_engine, get_async_db
    from open_webui.models.access_grants import AccessGrant
    from open_webui.models.chat_messages import ChatMessage
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.models.config import Config
    from open_webui.models.teams import Team, TeamMember
    from open_webui.models.users import User
    from open_webui.models.wilo import WiloNumber, WiloTarget, WiloTip
    from open_webui.models.wilo_impact import WiloImpactFeedback
    from open_webui.routers import chats, wilo_impact
    from open_webui.utils import wilo_impact as impact
    from open_webui.utils.auth import get_current_user

    path = Path(__file__).resolve().parents[1] / 'open_webui/migrations/versions/4111b0058e14_add_wilo_impact.py'
    spec = importlib.util.spec_from_file_location('impact_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == '17d183a1b5c2'

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, action)()
        if action == 'upgrade':
            stored = sa.inspect(connection).get_columns(WiloImpactFeedback.__tablename__)
            assert {col['name']: col['nullable'] for col in stored} == {
                col.name: col.nullable for col in WiloImpactFeedback.__table__.columns
            }
        else:
            assert not sa.inspect(connection).has_table(WiloImpactFeedback.__tablename__)
            assert sa.inspect(connection).has_table(Chat.__tablename__)

    def create(connection):
        Base.metadata.create_all(connection, tables=[
            model.__table__ for model in (AccessGrant, Chat, ChatMessage, Config, Team, TeamMember, User,
                                          WiloTarget, WiloNumber, WiloTip)
        ])
        migrate(connection, 'upgrade')

    def chat(user, chat_id=None, meta=None, started=True):
        return Chat(id=chat_id or _wilo_chat_id(user), user_id=user, title=PRIVATE, meta=meta or {'wilo': True},
                    wilo_next_brief_at=0 if started else None, created_at=NOW, updated_at=NOW)

    def reply(user, message_id='answer', *, chat_id=None, parent='question', **fields):
        chat_id = chat_id or _wilo_chat_id(user)
        return ChatMessage(**(
            {'id': f'{chat_id}-{message_id}', 'chat_id': chat_id, 'user_id': user, 'parent_id': parent,
             'role': 'assistant', 'done': True, 'model_id': 'wilo', 'content': PRIVATE,
             'created_at': NOW, 'updated_at': NOW} | fields
        ))

    def member(team_id, user_id, role='member'):
        return TeamMember(id=f'{team_id}-{user_id}', team_id=team_id, user_id=user_id, role=role,
                          status='joined', created_at=NOW, updated_at=NOW)

    def tip(id, author='author', team_id='north', shared_at=NOW):
        return WiloTip(id=id, author_id=author, team_id=team_id, text=f'Shared tip {id}',
                       created_at=NOW, shared_at=shared_at)

    def identity(request: Request):
        user_id = request.headers.get('x-test-user')
        if user_id not in USERS:
            raise HTTPException(401)
        request.state.auth_type = request.headers.get('x-test-auth', 'jwt')
        return SimpleNamespace(id=user_id, role='admin' if user_id == 'admin' else 'user')

    app = FastAPI()
    app.dependency_overrides[get_current_user] = identity
    app.include_router(wilo_impact.router)
    async with async_engine.begin() as connection:
        await connection.run_sync(create)
    async with get_async_db() as db:
        db.add_all([User(id=id, role='user', name=f'Staff name {id}') for id in USERS])
        db.add_all([chat(id, started=id != 'off') for id in USERS])
        db.add_all([
            Team(id='org', user_id='head', name='Example company', created_at=NOW, updated_at=NOW),
            Team(id='north', parent_id='org', user_id='lead', name='North team', created_at=NOW, updated_at=NOW),
            Team(id='south', parent_id='org', user_id='other-lead', name='South team', created_at=NOW, updated_at=NOW),
            chat('a', 'ordinary', {'ordinary': True}),
            chat('a', 'thread', {'wilo_thread': True, 'wilo_private': True, 'parent_chat_id': _wilo_chat_id('a')}),
        ])
        await db.flush()
        db.add_all([member('north', id) for id in STAFF])
        db.add_all([
            member('north', 'lead', 'owner'), member('south', 'other-lead', 'owner'), member('org', 'head', 'owner'),
            member('south', 'author'), member('south', 'outsider'),
            AccessGrant(id='cross', resource_type='wilo_tips', resource_id='south', principal_type='team',
                        principal_id='north', permission='read', created_at=NOW),
            tip('common'), tip('rare'), tip('cross-tip', team_id='south'), tip('draft', team_id=None, shared_at=None),
            *[reply(id) for id in STAFF],
            reply('a', 'regenerated'), reply('a', 'other-turn', parent='second-question'),
            reply('a', 'answer', chat_id='ordinary'), reply('a', 'answer', chat_id='thread'),
            reply('a', 'pending', done=False), reply('a', 'question', role='user', parent=None),
            reply('a', 'foreign-writer', user_id='b'), reply('a', 'wrong-model', model_id='other'),
            reply('a', 'error', error={'code': 'fixture'}),
            reply('a', 'interrupted', output=[{'type': 'message', 'status': 'incomplete'}]),
        ])
        await db.commit()
    await Config.upsert({'wilo.requests': 'on', 'wilo.team': 'org', 'wilo.tips': True})

    with (patch.object(chats, 'get_available_wilo_model', AsyncMock(side_effect=lambda _, user: (
        {'id': 'wilo'} if user.id != 'outsider' else None
    ))), patch.object(impact, 'time', return_value=NOW) as clock):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://example.test') as client:
            async def request(method, path='', user='a', status=200, auth='jwt', **kwargs):
                response = await client.request(method, ROOT + path, headers={
                    'x-test-user': user, 'x-test-auth': auth,
                }, **kwargs)
                assert response.status_code == status, response.text
                if status == 200:
                    assert response.headers['cache-control'] == 'no-store'
                    assert PRIVATE not in response.text and 'Staff name' not in response.text
                    return response.json()
                return None

            def source(user='a', message='answer'):
                return f'/messages/{_wilo_chat_id(user)}/{message}'

            def solution(id='common', version=NOW):
                return f'/tips/{id}?shared_at={version}'

            async def report(path, payload, user='a'):
                revision = (await request('GET', path, user))['revision']
                await request('PUT', path, user, status=204, json=payload | {'revision': revision})

            async def group(viewer='lead', team='north'):
                return next(row for row in (await request('GET', user=viewer))['teams'] if row['id'] == team)

            await request('GET', user='bad', status=401)
            await request('GET', user='off', status=409)
            await request('GET', user='outsider', status=404)
            await request('GET', auth='api_key', status=403)
            for invalid in ('none', 'pending', 'question', 'foreign-writer', 'wrong-model', 'error', 'interrupted'):
                await request('GET', source(message=invalid), status=404)
            await request('GET', source(user='b'), status=404)
            await request('PUT', source(user='b'), status=404, json=MEASURE | {'revision': 'unused'})
            await request('GET', '/messages/ordinary/answer', status=404)
            await request('GET', '/messages/thread/answer', user='b', status=404)

            draft = await request('GET', source())
            assert 'sukarela' in draft['notice'] and draft['feedback'] is None
            first = MEASURE | {'revision': draft['revision']}
            for invalid in ({'verification_minutes': True}, {'with_minutes': -1}, {'outcome': 'worked'}):
                await request('PUT', source(), status=422, json=first | invalid)
            await request('PUT', source(), status=204, json=first)
            await request('PUT', source(), status=204, json=first)
            own = (await request('GET'))['personal']
            assert own['time'] == {'responses': 1, **MEASURE, 'net_minutes': -5}
            record = own['feedback'][0]
            regenerated = await request('GET', source(message='regenerated'))
            assert regenerated['feedback']['id'] == record['id']
            record_path = f'/feedback/{record["id"]}'
            edit = {'revision': record['revision'], **MEASURE, 'without_minutes': 30}
            await request('PUT', record_path, status=204, json=edit)
            await request('PUT', source(), status=409, json=first)
            corrected = (await request('GET', source()))['feedback']
            assert corrected['revision'] != record['revision']
            assert (await request('GET'))['personal']['time']['net_minutes'] == 13
            await request('PUT', record_path, 'b', status=404, json=edit)
            withdraw = {'revision': corrected['revision']}
            await request('DELETE', record_path, 'b', status=204, json=withdraw)
            assert (await request('GET', source()))['feedback'] is not None
            for _ in range(2):
                await request('DELETE', record_path, status=204, json=withdraw)
            await request('PUT', source(), status=409, json=first)
            assert (await request('GET'))['personal']['feedback'] == []

            await report('/messages/thread/answer', MEASURE)
            assert (await request('GET'))['personal']['time']['responses'] == 1
            async with get_async_db() as db:
                await db.execute(sa.delete(Chat).where(Chat.id == 'thread'))
                await db.commit()
                thread_feedback = sa.select(WiloImpactFeedback.id).where(WiloImpactFeedback.chat_id == 'thread')
                assert not await db.scalar(thread_feedback)
            assert (await request('GET'))['personal']['time']['responses'] == 0
            await report(source(), MEASURE)
            await report(source(message='other-turn'), MEASURE)
            for user in STAFF[1:4]:
                await report(source(user), MEASURE, user)
            # Five records are still only four people.
            assert (await group())['time'] is None
            await report(source('e'), MEASURE, 'e')
            assert (await group())['time']['net_minutes'] == -30
            assert (await group('head', 'org'))['time'] is None  # No overlapping parent totals.
            assert (await request('GET', user='admin'))['teams'] == []
            assert (await request('GET', user='b'))['teams'] == []
            assert [row['id'] for row in (await request('GET', user='other-lead'))['teams']] == ['south']

            await request('GET', solution(), 'author', status=404)
            await request('PUT', solution(), 'author', status=404, json={'revision': 'new', 'outcome': 'worked'})
            await request('GET', solution('draft'), status=404)
            await request('GET', solution(version=0), status=409)
            await request('PUT', solution(), status=422, json={'revision': 'new', 'outcome': 'not_tried'})
            for user in STAFF[:5]:
                await report(solution(), {'outcome': 'worked' if user in STAFF[:3] else 'did_not_work'}, user)
            assert (await group())['reuse'] == {'attempts': 5, 'worked': 3, 'did_not_work': 2}
            assert (await group())['solutions'] == [{
                'tip_id': 'common', 'label': 'Shared tip common', 'attempts': 5, 'worked': 3, 'did_not_work': 2,
            }]
            a_tip = (await request('GET', solution()))['feedback']
            await request('PUT', f'/feedback/{a_tip["id"]}', status=204, json={
                'revision': a_tip['revision'], 'outcome': 'did_not_work',
            })
            assert (await group())['reuse'] == {'attempts': 5, 'worked': 2, 'did_not_work': 3}
            await report(solution('rare'), {'outcome': 'worked'})
            measured = await group()
            assert measured['reuse'] is None  # An exact total would reveal a suppressed tip by subtraction.
            assert [row['tip_id'] for row in measured['solutions']] == ['common']

            seen = await request('GET', solution('rare'))
            async with get_async_db() as db:
                await db.execute(
                    sa.update(WiloTip).where(WiloTip.id == 'rare').values(text='Changed in the same second')
                )
                await db.commit()
            await request('PUT', solution('rare'), status=409, json={'revision': seen['revision'], 'outcome': 'worked'})
            assert (await request('GET', solution('rare')))['feedback'] is None
            await report(solution('rare'), {'outcome': 'did_not_work'})

            for user in STAFF[:5]:
                await report(solution('cross-tip'), {'outcome': 'worked'}, user)
            cross_open = await request('GET', solution('cross-tip'))
            cross_record = cross_open['feedback']
            assert (await request('GET'))['personal']['reuse']['attempts'] == 3
            assert {row['tip_id'] for row in (await group())['solutions']} == {'common', 'cross-tip'}
            assert (await group('other-lead', 'south'))['solutions'] == []
            async with get_async_db() as db:
                await db.execute(sa.delete(AccessGrant).where(AccessGrant.id == 'cross'))
                await db.commit()
            assert [row['tip_id'] for row in (await group())['solutions']] == ['common']
            await request('GET', solution('cross-tip'), status=404)
            await request('PUT', solution('cross-tip'), status=404, json={
                'revision': cross_open['revision'], 'outcome': 'did_not_work',
            })
            await request('PUT', f'/feedback/{cross_record["id"]}', status=404, json={
                'revision': cross_record['revision'], 'outcome': 'worked',
            })
            after = (await request('GET'))['personal']
            hidden = next(row for row in after['feedback'] if row['id'] == cross_record['id'])
            assert hidden['editable'] is False and 'label' not in hidden
            assert after['reuse']['attempts'] == 2
            await request('DELETE', f'/feedback/{hidden["id"]}', status=204, json={'revision': hidden['revision']})

            async with get_async_db() as db:
                await db.execute(sa.delete(TeamMember).where(TeamMember.id == 'north-e'))
                db.add(member('south', 'e'))
                await db.commit()
            assert (await group())['time'] is None and (await group())['solutions'] == []
            assert (await group('other-lead', 'south'))['time'] is None  # No movement of historical feedback.
            async with get_async_db() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(WiloImpactFeedback).where(
                    WiloImpactFeedback.user_id == 'b'
                )) == 3
                assert await impact.erase_impact('b', db=db) == 3
                await db.rollback()
            assert await impact.erase_impact('b') == 3
            assert (await request('GET', user='b'))['personal']['feedback'] == []
            async with get_async_db() as db:
                await db.execute(sa.delete(TeamMember).where(TeamMember.id == 'north-lead'))
                await db.commit()
            assert (await request('GET', user='lead'))['teams'] == []

            # Expiry hides data before the maintenance job and stale replays still fail after purge.
            clock.return_value += impact.RETENTION_DAYS * 86400
            assert (await request('GET'))['personal']['feedback'] == []
            assert await impact.cleanup_impact() > 0
            await request('PUT', source(), status=409, json=first)
            assert await impact.cleanup_impact() == 0
    async with async_engine.begin() as connection:
        await connection.run_sync(migrate, 'downgrade')
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='wilo-impact-test-') as directory:
        static_dir = Path(directory) / 'static'
        static_dir.mkdir()
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(static_dir), 'FRONTEND_BUILD_DIR': str(Path(directory) / 'build'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': 'impact-test-only', 'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': 'impact-test-only', 'LICENSE_BLOB_PATH': '',
            'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true', 'ENABLE_FUNCTIONS': 'false',
            'ENABLE_TOOLS': 'false', 'ENABLE_TOOL_SERVERS': 'false', 'ENABLE_OTEL': 'false',
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '', 'GLOBAL_LOG_LEVEL': 'ERROR',
        })
        asyncio.run(_check())
