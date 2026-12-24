"""An employee's own V3 requests: the ERP check, the saved list, Aktivitas and the brief, on a disposable database."""

import asyncio
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo


WIB = ZoneInfo('Asia/Jakarta')
NS = 1_000_000_000
# Friday 8 January 2027, inside working hours.
START = datetime(2027, 1, 8, 9, 0, tzinfo=WIB)
MODEL = {'id': 'wilo', 'info': {'meta': {'toolIds': ['server:mcp:erp']}}}
CONNECTION = {'type': 'mcp', 'info': {'id': 'erp'}}


def test_wilo_work():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Erp:
    """The `task_list` contract of wilopo-service, with each employee's own tasks."""

    def __init__(self):
        self.employees = {'alice': '101', 'bob': '102', 'carol': '103'}
        self.tasks = {}
        self.disconnected = set()
        self.calls = []
        self.answer = None
        self.page_size = 100
        self.open_clients = 0

    def assign(self, number, employee, at, name='Ubah marking 102/WC-CONTOH', creator='Sari', kind='complaint'):
        self.tasks[str(number)] = {
            'owner': employee, 'name': name, 'creator_name': creator, 'kind': kind,
            'assigned_at': at, 'resolved_at': None, 'updated_at': at,
        }

    def close(self, number, at):
        self.tasks[str(number)].update(resolved_at=at, updated_at=at)

    def reopen(self, number, at):
        self.tasks[str(number)].update(resolved_at=None, updated_at=at)

    async def connect(self, _request, server_id, user, extra_params):
        from open_webui.utils.tools import MCPAuthRequiredError

        assert server_id == 'erp' and extra_params == {}
        if user.id in self.disconnected:
            raise MCPAuthRequiredError('Auth required')
        self.open_clients += 1
        return SimpleNamespace(
            call_tool_raw=lambda name, args: self.call(user.id, name, args), disconnect=self.disconnect
        ), [{'name': 'task_list'}]

    async def disconnect(self):
        self.open_clients -= 1

    async def call(self, user_id, name, args):
        assert name == 'task_list'
        assert args['scope'] == 'own' and args['assigned_to_me'] is True and args['limit'] == 100
        self.calls.append((user_id, dict(args)))
        if self.answer:
            return self.answer(args)
        since = datetime.fromisoformat(args['changed_since'])
        assert since.tzinfo is not None
        employee = self.employees[user_id]
        rows = [
            (int(number), task) for number, task in self.tasks.items()
            if task['owner'] == employee and task['updated_at'] >= since
            and (args['status'] == 'resolved') == (task['resolved_at'] is not None)
        ]
        rows.sort(reverse=True)
        start = int(args.get('cursor', 0))
        page = rows[start:start + self.page_size]
        more = len(rows) > start + self.page_size
        return {'structuredContent': {
            'employee_id': employee,
            'items': [{
                'id': str(number), 'code': f'T-{number}', 'name': task['name'], 'status': args['status'],
                'priority': None, 'created_at': task['assigned_at'].isoformat(), 'due_at': None,
                'creator_name': task['creator_name'], 'assignee_name': user_id, 'kind': task['kind'],
                'assigned_at': task['assigned_at'].isoformat(),
                'resolved_at': task['resolved_at'] and task['resolved_at'].isoformat(),
            } for number, task in page],
            'pagination': {'type': 'cursor', 'limit': 100, 'has_next': more,
                           'next_cursor': str(start + self.page_size) if more else None},
            'fetched_at': datetime.now(WIB).isoformat(),
        }}


class Clock:
    def __init__(self, now):
        self.now = now

    def set(self, now):
        self.now = now

    def time(self):
        return self.now.timestamp()

    def time_ns(self):
        return int(self.now.timestamp()) * NS

    def datetime(self):
        clock = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now.astimezone(tz)

        return Frozen


def _migration_check():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from open_webui.models.wilo import WiloEmployee, WiloItem

    path = next(Path(__file__).resolve().parents[1].glob('open_webui/migrations/versions/*_add_wilo_requests.py'))
    spec = importlib.util.spec_from_file_location('wilo_requests_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite://')
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            inspector = sa.inspect(connection)
            for table in (WiloEmployee.__table__, WiloItem.__table__):
                columns = {column['name']: column['nullable'] for column in inspector.get_columns(table.name)}
                assert columns == {column.name: column.nullable for column in table.columns}
            assert [key['column_names'] for key in inspector.get_unique_constraints('wilo_item')] == [['user_id', 'source_key']]
            assert [key['column_names'] for key in inspector.get_unique_constraints('wilo_employee')] == [['erp_employee_id']]
            migration.downgrade()
            assert not sa.inspect(connection).get_table_names()
    engine.dispose()


async def _check():
    import httpx
    from fastapi import FastAPI, HTTPException, Request
    from open_webui.internal.db import Base, async_engine, get_async_db
    from open_webui.models.chats import Chat, Chats, _wilo_chat_id
    from open_webui.models.config import Config
    from open_webui.models.users import User, Users
    from open_webui.models.wilo import WiloEmployee, WiloItem
    from open_webui.routers import chats, configs
    from open_webui.socket.main import sio
    from open_webui.utils import tools, wilo, wilo_work
    from open_webui.utils.auth import get_current_user, get_verified_user
    from sqlalchemy import select

    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with get_async_db() as db:
        for uid in ('alice', 'bob', 'carol', 'admin'):
            db.add(User(id=uid, name=uid, email=f'{uid}@example.test', role='admin' if uid == 'admin' else 'user',
                        last_active_at=1, created_at=1, updated_at=1))
        await db.commit()

    erp = Erp()
    clock = Clock(START)
    app = FastAPI()
    app.state.redis = None
    app.state.oauth_client_manager = SimpleNamespace(get_oauth_token=AsyncMock(return_value={
        'access_token': 'fixture', 'scope': 'openid email https://www.googleapis.com/auth/gmail.readonly',
    }))

    def authenticated(request: Request):
        user_id = request.headers.get('x-test-user')
        if not user_id:
            raise HTTPException(status_code=401)
        return SimpleNamespace(id=user_id, role='admin' if user_id == 'admin' else 'user', name=user_id,
                               email=f'{user_id}@example.test')

    app.dependency_overrides[get_verified_user] = authenticated
    app.dependency_overrides[get_current_user] = authenticated
    app.include_router(chats.router, prefix='/chats')
    app.include_router(configs.router, prefix='/configs')
    grants = {'alice': MODEL, 'bob': MODEL, 'carol': MODEL}

    async def owner_model(_request, owner):
        model = grants.get(owner)
        return (await Users.get_user_by_id(owner), model) if model else (None, None)

    async def eligible(user, _model, toolkits=wilo.GOOGLE_TOOLS):
        return {'erp': CONNECTION} if 'erp' in toolkits else {}

    async def items(user_id):
        async with get_async_db() as db:
            return {
                item.source_key.removeprefix('v3_task:'): item
                for item in await db.scalars(select(WiloItem).where(WiloItem.user_id == user_id))
            }

    async def employee(user_id):
        async with get_async_db() as db:
            return await db.get(WiloEmployee, user_id)

    async def check(at=None):
        """Run the scheduler's check, at this moment, for everyone who is due."""
        if at:
            clock.set(at)
        erp.calls.clear()
        await wilo_work.check_due_requests(app)
        assert erp.open_clients == 0
        return {user_id for user_id, _ in erp.calls}

    with ExitStack() as stack:
        for target, name, value in (
            (tools, 'connect_mcp_server', erp.connect), (wilo_work, '_eligible_servers', eligible),
            (wilo_work, '_owner_model', owner_model), (wilo, '_eligible_servers', eligible),
            (wilo, '_owner_model', owner_model), (wilo_work, 'time', clock.time),
            (wilo_work, 'datetime', clock.datetime()), (wilo, 'time_ns', clock.time_ns),
        ):
            stack.enter_context(patch.object(target, name, value))
        stack.enter_context(patch.object(chats, 'time', wraps=chats.time, time_ns=clock.time_ns))
        stack.enter_context(patch.object(
            chats, 'get_available_wilo_model', AsyncMock(side_effect=lambda _request, user: grants.get(user.id))
        ))
        stack.enter_context(patch.object(sio, 'emit', new_callable=AsyncMock))
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://webui.test')

        async def request(method, path, user, **kwargs):
            return await client.request(method, path, headers={'x-test-user': user} if user else {}, **kwargs)

        async def mode(value):
            response = await request('POST', '/configs/wilo/requests', 'admin', json={'mode': value})
            assert response.status_code == 200 and response.json() == {'mode': value}, response.text

        async def activity(user):
            response = await request('GET', '/chats/wilo/activity', user)
            assert response.status_code == 200, response.text
            assert response.headers['cache-control'] == 'no-store'
            return response.json()['requests']

        # Only admins see or change the setting. It starts off, and off reads nothing.
        assert (await request('GET', '/configs/wilo/requests', 'admin')).json() == {'mode': 'off'}
        for user in ('alice', None):
            assert (await request('GET', '/configs/wilo/requests', user)).status_code == 401
            assert (await request('POST', '/configs/wilo/requests', user, json={'mode': 'on'})).status_code == 401
        assert (await request('POST', '/configs/wilo/requests', 'admin', json={'mode': 'all'})).status_code == 422
        for user in ('alice', 'bob', 'carol'):
            assert (await request('POST', '/chats/wilo', user)).status_code == 200
        for user in ('alice', 'bob'):
            assert (await request('POST', '/chats/wilo/start', user)).status_code == 200
        erp.assign(1, '101', START - timedelta(days=8), 'Sudah lama')
        erp.assign(2, '101', START - timedelta(days=3), 'Revisi invoice ukur ulang JKT')
        erp.assign(3, '101', START - timedelta(days=1), 'Klaim barang hilang', creator='Budi')
        erp.assign(4, '101', START - timedelta(days=2), 'Sudah ditutup')
        erp.close(4, START - timedelta(days=1))
        erp.assign(5, '102', START - timedelta(hours=1), 'Milik Bob')
        assert await check() == set() and not await items('alice') and await activity('alice') is None

        # The test mode saves the list and shows it to nobody. Carol never started Wilo, so nothing reads for her.
        await mode('shadow')
        assert await check() == {'alice', 'bob'}
        assert {number: item.status for number, item in (await items('alice')).items()} == {
            '2': 'open', '3': 'open', '4': 'done',
        }
        assert set(await items('bob')) == {'5'} and await employee('carol') is None
        assert await activity('alice') is None
        assert await wilo_work.brief_requests('alice', clock.now) is None

        await mode('on')
        shown = await activity('alice')
        assert [(item['title'], item['from'], item['url']) for item in shown['open']] == [
            ('Revisi invoice ukur ulang JKT', 'Sari', 'https://work.wilopocargo.com/task/2/detail'),
            ('Klaim barang hilang', 'Budi', 'https://work.wilopocargo.com/task/3/detail'),
        ]
        assert shown['done_this_week'] == 1 and shown['checked_at'] == int(START.timestamp())
        assert [item['title'] for item in (await activity('bob'))['open']] == ['Milik Bob']
        # Nobody can ask for someone else's list, and an admin without Wilo has none.
        assert (await request('GET', '/chats/wilo/activity', 'admin')).status_code == 404
        assert (await request('GET', '/chats/wilo/activity', None)).status_code == 401

        # Nothing is due again within half an hour. Two workers cannot both take the same employee.
        assert await check(START + timedelta(minutes=20)) == set()
        later = START + timedelta(minutes=31)
        clock.set(later)
        assert sorted(await asyncio.gather(*(
            wilo_work._claim('alice', int(later.timestamp())) for _ in range(2)
        ))) == [False, True]
        await _due_now('alice', 'bob')

        # Closed by anyone counts as done, with V3's time. Reopening keeps the first start time.
        erp.close(2, START + timedelta(minutes=10))
        erp.assign(6, '101', START + timedelta(minutes=5), 'Buka dan tutup di antara dua pemeriksaan')
        erp.close(6, START + timedelta(minutes=15))
        assert await check(later) == {'alice', 'bob'}
        saved = await items('alice')
        assert (saved['2'].status, saved['2'].done_at) == ('done', int((START + timedelta(minutes=10)).timestamp()))
        assert saved['6'].status == 'done'
        first = saved['2'].started_at
        erp.reopen(2, later + timedelta(minutes=5))
        await check(later + timedelta(minutes=31))
        saved = await items('alice')
        assert (saved['2'].status, saved['2'].done_at, saved['2'].started_at) == ('open', None, first)

        # Deleted in V3, or given to a colleague: it leaves this list, and the colleague gets it.
        del erp.tasks['3']
        moved_at = later + timedelta(minutes=40)
        erp.tasks['2'].update(owner='102', assigned_at=moved_at, updated_at=moved_at)
        await check(later + timedelta(minutes=62))
        assert {number: item.status for number, item in (await items('alice')).items()} == {
            '2': 'removed', '3': 'removed', '4': 'done', '6': 'done',
        }
        assert (await items('bob'))['2'].started_at == int(moved_at.timestamp())

        # Every page is read. An answer that is refused, broken, incomplete or from an older ERP changes nothing.
        erp.page_size = 2
        now = later + timedelta(minutes=93)
        for number in range(20, 25):
            erp.assign(number, '101', now - timedelta(minutes=number), f'Permintaan {number}')
        await check(now)
        assert sum(item.status == 'open' for item in (await items('alice')).values()) == 5
        before = {number: item.status for number, item in (await items('alice')).items()}
        checked_at = (await employee('alice')).checked_at
        good = {'employee_id': '101', 'items': [], 'pagination': {'has_next': False}}
        for broken in (
            {'isError': True, 'content': []},
            {'structuredContent': None},
            {'structuredContent': {key: value for key, value in good.items() if key != 'employee_id'}},
            {'structuredContent': {**good, 'pagination': {'has_next': True}}},
            {'structuredContent': {**good, 'pagination': {'has_next': True, 'next_cursor': 'again'}}},
            {'structuredContent': {**good, 'items': [{'id': '9', 'name': 'x', 'status': 'created'}]}},
        ):
            erp.answer = lambda _args, result=broken: result
            now += timedelta(minutes=31)
            await check(now)
            assert {number: item.status for number, item in (await items('alice')).items()} == before
            assert (await employee('alice')).checked_at == checked_at
        erp.answer = None

        # An expired sign-in changes nothing either. Reconnecting reads again within a minute, not every few seconds.
        erp.disconnected.add('alice')
        now += timedelta(minutes=31)
        assert await check(now) == {'bob'} and (await employee('alice')).checked_at == checked_at
        erp.disconnected.clear()
        clock.set(now + timedelta(seconds=30))
        await wilo_work.check_soon('alice')
        assert await check() == set()
        clock.set(now + timedelta(seconds=90))
        await wilo_work.check_soon('alice')
        assert await check() == {'alice'} and (await employee('alice')).checked_at == int(clock.now.timestamp())
        await wilo_work.check_soon('alice')
        assert await check(clock.now + timedelta(seconds=90)) == set()

        # A paused employee, a lost preset, Sundays and nights are left alone.
        assert (await request('POST', '/chats/wilo/brief', 'bob', json={'enabled': False})).status_code == 200
        now = datetime(2027, 1, 9, 9, 0, tzinfo=WIB)
        assert await check(now) == {'alice'}
        assert (await request('POST', '/chats/wilo/brief', 'bob', json={'enabled': True})).status_code == 200
        grants['alice'] = None
        assert await check(now + timedelta(minutes=31)) == {'bob'}
        grants['alice'] = MODEL
        assert await check(datetime(2027, 1, 10, 9, 0, tzinfo=WIB)) == set()
        assert await check(datetime(2027, 1, 11, 6, 59, tzinfo=WIB)) == set()
        assert await check(datetime(2027, 1, 11, 18, 0, tzinfo=WIB)) == set()

        # One V3 login serves one account. Signing in as someone else drops the first person's requests.
        erp.employees['bob'] = '101'
        kept = set(await items('bob'))
        await check(datetime(2027, 1, 12, 9, 0, tzinfo=WIB))
        assert set(await items('bob')) == kept and (await employee('bob')).erp_employee_id == '102'
        erp.employees.update(alice='777', bob='102')
        erp.assign(70, '777', datetime(2027, 1, 12, 8, 0, tzinfo=WIB), 'Milik akun lain')
        now = datetime(2027, 1, 12, 9, 31, tzinfo=WIB)
        await check(now)
        assert not await items('alice') and (await employee('alice')).checked_at is None
        await check(now + timedelta(seconds=10))
        assert set(await items('alice')) == {'70'} and (await employee('alice')).erp_employee_id == '777'

        await _check_brief(app, erp, clock, check, activity, grants)

        # Closed requests go after 30 days. Deleting the account removes the rest.
        assert await items('bob')
        for number in [number for number, task in erp.tasks.items() if task['owner'] == '102']:
            erp.close(number, clock.now)
        await check(clock.now + timedelta(minutes=31))
        assert all(item.status == 'done' for item in (await items('bob')).values())
        await check(clock.now + timedelta(days=33))
        assert not await items('bob')
        await Users.delete_user_by_id('alice')
        assert not await items('alice') and await employee('alice') is None
        async with get_async_db() as db:
            assert not await db.get(Chat, _wilo_chat_id('alice'))
        await client.aclose()
    await async_engine.dispose()


async def _due_now(*user_ids):
    from open_webui.internal.db import get_async_db
    from open_webui.models.wilo import WiloEmployee
    from sqlalchemy import update

    async with get_async_db() as db:
        await db.execute(update(WiloEmployee).where(WiloEmployee.user_id.in_(user_ids)).values(next_check_at=0))
        await db.commit()


async def _check_brief(app, erp, clock, check, activity, grants):
    """The list reaches someone who connected only ERP, and survives a failing Google or model."""
    from open_webui.internal.db import get_async_db
    from open_webui.models.chat_messages import ChatMessages
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.utils import wilo, wilo_summary

    chat_id = _wilo_chat_id('alice')

    async def brief(day, *, summary=None, google=None):
        """Deliver that morning's brief and return the new message, if any."""
        at = datetime(2027, 1, day, 7, 30, 5, tzinfo=WIB)
        clock.set(at)
        async with get_async_db() as db:
            row = await db.get(Chat, chat_id)
            row.wilo_next_brief_at = clock.time_ns() - NS
            await db.commit()
        before = set(await ChatMessages.get_messages_map_by_chat_id(chat_id) or {})
        claims = dict(await wilo.claim_due_wilo_briefs(clock.time_ns()))
        with (
            patch.object(wilo, 'wilo_connections', return_value=google or {}),
            patch.object(wilo_summary, 'summarize', side_effect=summary or AssertionError('No Google source')),
        ):
            await wilo.execute_wilo_brief(app, chat_id, claims[chat_id])
        messages = await ChatMessages.get_messages_map_by_chat_id(chat_id) or {}
        new = [message['content'] for key, message in messages.items() if key not in before]
        assert len(new) <= 1
        async with get_async_db() as db:
            row = await db.get(Chat, chat_id)
            return new[0] if new else None, row.meta

    # Titles are written by colleagues. They must show as typed and never become links, HTML or formatting.
    for number, name in enumerate((
        '1. [klik](https://jahat.test) <b>x</b>', 'www.jahat.test *tebal* _miring_', 'Ubah marking 102/WC-CONTOH',
        'Biasa', 'Biasa juga', 'Keenam',
    ), 71):
        erp.assign(number, '777', datetime(2027, 1, 12, 10, number - 70, tzinfo=WIB), name, creator='Sari @ops')
    await check(datetime(2027, 1, 13, 7, 0, tzinfo=WIB))
    content, meta = await brief(13)
    lines = content.split('\n')
    assert lines[0] == 'Ada 7 permintaan yang belum selesai di V3:' and lines[-1] == '- 2 lainnya di Aktivitas'
    assert len(lines) == 7
    assert lines[1] == '- [Milik akun lain](https://work.wilopocargo.com/task/70/detail), dari Sari, sejak kemarin'
    assert lines[4] == (
        '- [Ubah marking 102/WC-CONTOH](https://work.wilopocargo.com/task/73/detail), dari Sari \\@ops, sejak kemarin'
    )
    assert content.count('[') == content.count('](https://work.wilopocargo.com/task/') == 5
    active = re.sub(r'\\.', '', content.replace('https://work.wilopocargo.com/task/', ''))
    assert not re.search(r'[\\`*_{}<>#$&@^|~!=+]|://|www\.', active), active
    # A list alone must not use up the first brief that connecting Gmail later starts.
    assert meta['wilo_activity']['result'] == 'posted' and meta.get('wilo_first_brief_pending') is True

    # With Google connected, the list comes first and the summary follows. A failed summary keeps the list.
    google = {'gmail': {'access_token': 'fixture', 'client_id': 'mcp:gmail'}}

    async def summarized(*_args, activity, **_kwargs):
        activity['result'] = 'posted'
        return 'Balas email vendor.'

    async def failed(*_args, activity, **_kwargs):
        activity['result'] = 'unavailable'

    await check(datetime(2027, 1, 14, 7, 0, tzinfo=WIB))
    content, meta = await brief(14, summary=failed, google=google)
    assert content.startswith('Ada 7 permintaan') and meta['wilo_activity']['result'] == 'partial'
    assert 'sudah 2 hari' in content and meta.get('wilo_first_brief_pending') is True
    await check(datetime(2027, 1, 15, 7, 0, tzinfo=WIB))
    content, meta = await brief(15, summary=summarized, google=google)
    assert content.startswith('Ada 7 permintaan') and content.endswith('\n\nBalas email vendor.')
    assert meta['wilo_activity']['result'] == 'posted' and 'wilo_first_brief_pending' not in meta

    # An old list is never presented as today's. After a week without V3, the brief stops mentioning it.
    content, _ = await brief(16)
    assert content.startswith('Saya belum bisa cek permintaan di V3 hari ini.') and 'Ubah marking' not in content
    assert (await brief(25))[0] is None
    assert len((await activity('alice'))['open']) == 7

    # Losing access to Wilo stops the list. So does having nothing open.
    await check(datetime(2027, 1, 26, 7, 0, tzinfo=WIB))
    grants['alice'] = None
    assert (await brief(26))[0] is None
    grants['alice'] = {'id': 'wilo', 'info': {'meta': {'toolIds': ['server:mcp:erp']}}}
    for number in range(70, 77):
        erp.close(number, datetime(2027, 1, 26, 8, 0, tzinfo=WIB))
    await check(datetime(2027, 1, 27, 7, 0, tzinfo=WIB))
    assert (await brief(27))[0] is None
    assert (await activity('alice')) == {
        'checked_at': int(datetime(2027, 1, 27, 7, 0, tzinfo=WIB).timestamp()), 'open': [], 'done_this_week': 7,
    }


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-work-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'LICENSE_BLOB_PATH': '',
            'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true', 'ENABLE_TOOL_SERVERS': 'true',
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '',
        })
        _migration_check()
        asyncio.run(_check())
