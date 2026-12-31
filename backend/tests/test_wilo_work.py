"""An employee's own V3 requests: the ERP check, the saved list, Aktivitas and the brief, on a disposable database."""

import asyncio
import importlib.util
import logging
import os
import re
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo


WIB = ZoneInfo('Asia/Jakarta')
NS = 1_000_000_000
# Friday 8 January 2027, inside working hours.
START = datetime(2027, 1, 8, 9, 0, tzinfo=WIB)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# Just after nothing is due any more from the check before.
NEXT = timedelta(minutes=31)
MODEL = {'id': 'wilo', 'info': {'meta': {'toolIds': ['server:mcp:erp']}}}
CONNECTION = {'type': 'mcp', 'info': {'id': 'erp'}}


def test_wilo_work():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Erp:
    """The `task_list` contract of wilopo-service: the tasks each employee received or made."""

    def __init__(self):
        self.employees = {'alice': '101', 'bob': '102', 'carol': '103'}
        self.tasks = {}
        self.down = False
        self.refused = None
        self.between = None
        self.tools = [{'name': 'task_list'}]
        self.calls = []
        self.answer = None
        self.page_size = 100
        self.open_clients = 0

    def assign(self, number, employee, at, name='Ubah marking 102/WC-CONTOH', creator='Sari', maker=None):
        self.tasks[str(number)] = {
            'owner': employee, 'maker': maker, 'name': name, 'creator_name': creator, 'kind': 'complaint',
            'assigned_at': at, 'resolved_at': None, 'updated_at': at,
        }

    def close(self, number, at):
        self.tasks[str(number)].update(resolved_at=at, updated_at=at)

    def reopen(self, number, at):
        self.tasks[str(number)].update(resolved_at=None, updated_at=at)

    async def connect(self, _request, server_id, user, extra_params):
        from open_webui.models.oauth_sessions import OAuthSessions
        from open_webui.utils.tools import MCPAuthRequiredError

        assert server_id == 'erp' and extra_params == {}
        session = await OAuthSessions.get_session_by_provider_and_user_id('mcp:erp', user.id)
        if self.down or not (session and session.token):
            raise MCPAuthRequiredError('Auth required')
        if self.refused:
            raise self.refused
        self.open_clients += 1
        return SimpleNamespace(
            call_tool_raw=lambda name, args: self.call(user.id, name, args), disconnect=self.disconnect
        ), self.tools

    async def disconnect(self):
        self.open_clients -= 1

    async def call(self, user_id, name, args):
        assert name == 'task_list'
        assert set(args) - {'cursor'} == {'scope', 'status', 'limit', 'changed_since'}
        assert args['scope'] == 'own' and args['limit'] == 100
        self.calls.append((user_id, dict(args)))
        if self.answer:
            return self.answer(args)
        since = datetime.fromisoformat(args['changed_since'])
        assert since.tzinfo is not None
        employee = self.employees[user_id]
        rows = [
            (int(number), task) for number, task in self.tasks.items()
            if employee in (task['owner'], task['maker']) and task['updated_at'] >= since
            and (args['status'] == 'resolved') == (task['resolved_at'] is not None)
        ]
        rows.sort(reverse=True)
        start = int(args.get('cursor', 0))
        page = rows[start:start + self.page_size]
        more = len(rows) > start + self.page_size
        answer = {'structuredContent': {
            'employee_id': employee,
            'items': [self.item(number, task, args['status'], employee) for number, task in page],
            'pagination': {'type': 'cursor', 'limit': 100, 'has_next': more,
                           'next_cursor': str(start + self.page_size) if more else None},
            'fetched_at': datetime.now(WIB).isoformat(),
        }}
        if self.between and args['status'] == 'created':
            self.between()
        return answer

    @staticmethod
    def item(number, task, status, employee):
        return {
            'id': str(number), 'code': f'T-{number}', 'name': task['name'], 'status': status, 'priority': None,
            'created_at': task['assigned_at'].isoformat(), 'due_at': None, 'creator_name': task['creator_name'],
            'assignee_name': {'101': 'Alice', '102': 'Bob'}.get(task['owner'], ''), 'kind': task['kind'],
            'assigned_to_me': task['owner'] == employee,
            'assigned_at': task['assigned_at'].isoformat(),
            'resolved_at': task['resolved_at'] and task['resolved_at'].isoformat(),
        }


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


class World:
    """A fresh database, a fake ERP and a clock. Alice and Bob started Wilo and connected ERP. Carol did neither."""

    def __init__(self, mode='on'):
        self.start_mode = mode
        self.erp, self.clock, self.patches = Erp(), Clock(START), ExitStack()
        self.grants = {'alice': MODEL, 'bob': MODEL, 'carol': MODEL}

    async def __aenter__(self):
        import httpx
        from fastapi import FastAPI, HTTPException, Request
        from open_webui.internal.db import Base, async_engine, get_async_db
        from open_webui.models import oauth_sessions
        from open_webui.models.oauth_sessions import OAuthSessions
        from open_webui.models.users import User, Users
        from open_webui.routers import chats, configs
        from open_webui.socket.main import sio
        from open_webui.utils import tools, wilo, wilo_work
        from open_webui.utils.auth import get_current_user, get_verified_user

        self.db, self.work = get_async_db, wilo_work
        async with async_engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
        async with get_async_db() as db:
            for uid in ('alice', 'bob', 'carol', 'admin'):
                db.add(User(id=uid, name=uid, email=f'{uid}@example.test', role='admin' if uid == 'admin' else 'user',
                            last_active_at=1, created_at=1, updated_at=1))
            await db.commit()
        self.patches.enter_context(patch.object(oauth_sessions, 'time', SimpleNamespace(time=self.clock.time)))
        self.clock.set(START - HOUR)
        for uid in ('alice', 'bob'):
            await OAuthSessions.create_session(uid, 'mcp:erp', {'access_token': 'fixture'})
        self.clock.set(START)

        self.app = app = FastAPI()
        app.state.redis = None
        app.state.oauth_client_manager = SimpleNamespace(get_oauth_token=AsyncMock(return_value={
            'access_token': 'fixture', 'scope': 'openid email https://www.googleapis.com/auth/gmail.readonly',
        }))

        def authenticated(request: Request):
            user_id = request.headers.get('x-test-user')
            if not user_id:
                raise HTTPException(status_code=401)
            request.state.auth_type, request.state.claims = request.headers.get('x-test-auth', 'jwt'), {}
            return SimpleNamespace(id=user_id, role='admin' if user_id == 'admin' else 'user', name=user_id,
                                   email=f'{user_id}@example.test')

        app.dependency_overrides[get_verified_user] = authenticated
        app.dependency_overrides[get_current_user] = authenticated
        app.include_router(chats.router, prefix='/chats')
        app.include_router(configs.router, prefix='/configs')

        async def owner_model(_request, owner):
            model = self.grants.get(owner)
            return (await Users.get_user_by_id(owner), model) if model else (None, None)

        async def eligible(_user, model, toolkits=wilo.GOOGLE_TOOLS):
            offered = 'erp' in toolkits and 'server:mcp:erp' in model['info']['meta']['toolIds']
            return {'erp': CONNECTION} if offered else {}

        for target, name, value in (
            (tools, 'connect_mcp_server', self.erp.connect), (wilo_work, '_eligible_servers', eligible),
            (wilo_work, '_owner_model', owner_model), (wilo, '_eligible_servers', eligible),
            (wilo, '_owner_model', owner_model), (wilo_work, 'time', self.clock.time), (wilo_work, '_forget_at', 0),
            (wilo_work, 'datetime', self.clock.datetime()), (wilo, 'time_ns', self.clock.time_ns),
            (chats, 'get_available_wilo_model', AsyncMock(side_effect=lambda _request, user: self.grants.get(user.id))),
        ):
            self.patches.enter_context(patch.object(target, name, value))
        self.patches.enter_context(patch.object(chats, 'time', wraps=chats.time, time_ns=self.clock.time_ns))
        self.patches.enter_context(patch.object(sio, 'emit', new_callable=AsyncMock))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://webui.test')
        for user in ('alice', 'bob', 'carol'):
            assert (await self.request('POST', '/chats/wilo', user)).status_code == 200
        for user in ('alice', 'bob'):
            assert (await self.request('POST', '/chats/wilo/start', user)).status_code == 200
        if self.start_mode:
            await self.mode(self.start_mode)
        return self

    async def __aexit__(self, *_exc):
        self.patches.close()
        await self.client.aclose()

    async def request(self, method, path, user, **kwargs):
        return await self.client.request(method, path, headers={'x-test-user': user} if user else {}, **kwargs)

    async def mode(self, value):
        response = await self.request('POST', '/configs/wilo/requests', 'admin', json={'mode': value})
        assert response.status_code == 200 and response.json() == {'mode': value}, response.text

    async def check(self, at=None):
        """Run the scheduler's check at this moment for everyone who is due. Returns whose tasks were read."""
        if at:
            self.clock.set(at)
        self.erp.calls.clear()
        await self.work.check_due_requests(self.app)
        assert self.erp.open_clients == 0
        return {user_id for user_id, _ in self.erp.calls}

    async def activity(self, user='alice'):
        response = await self.request('GET', '/chats/wilo/activity', user)
        assert response.status_code == 200, response.text
        assert response.headers['cache-control'] == 'no-store'
        return response.json()['requests']

    async def titles(self, user='alice'):
        return [item['title'] for item in (await self.activity(user))['open']]

    async def line(self, activity=None, user='alice'):
        """The brief's lines now. Pass the same activity again for the brief after it."""
        activity = {} if activity is None else activity
        return await self.work.brief_requests(SimpleNamespace(id=user), self.grants[user], self.clock.now, activity)

    async def items(self, user='alice'):
        from open_webui.models.wilo import WiloItem
        from sqlalchemy import select

        async with self.db() as db:
            rows = await db.scalars(select(WiloItem).where(WiloItem.user_id == user))
            return {item.source_key.removeprefix('v3_task:'): item for item in rows}

    async def statuses(self, user='alice'):
        return {number: item.status for number, item in (await self.items(user)).items()}

    async def employee(self, user='alice'):
        from open_webui.models.wilo import WiloEmployee

        async with self.db() as db:
            return await db.get(WiloEmployee, user)

    async def sign_in(self, user='alice', token=None):
        """Sign in to ERP again, which makes a new session. An empty token is what a refused refresh leaves behind."""
        from open_webui.models.oauth_sessions import OAuthSessions

        session = await OAuthSessions.get_session_by_provider_and_user_id('mcp:erp', user)
        if token:
            await OAuthSessions.delete_session_by_id(session.id)
            await OAuthSessions.create_session(user, 'mcp:erp', token)
        else:
            await OAuthSessions.update_session_by_id(session.id, {})


SIGNED_IN = {'access_token': 'fixture'}


@contextmanager
def migrated(*models):
    """An empty database after Wilo's migrations. They must match these models, and undoing them must leave nothing."""
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    versions, migrations = Path(__file__).resolve().parents[1] / 'open_webui/migrations/versions', []
    for name in (
        'requests', 'targets', 'blockers', 'tips', 'division_requests', 'numbers', 'sources', 'devices', 'actions', 'questions',
        'rules', 'channels',
    ):
        spec = importlib.util.spec_from_file_location(name, next(versions.glob(f'*_add_wilo_{name}.py')))
        migrations.append(importlib.util.module_from_spec(spec))
        spec.loader.exec_module(migrations[-1])
    engine = sa.create_engine('sqlite://')
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        for migration in migrations:
            migration.upgrade()
        for table in (model.__table__ for model in models):
            columns = {column['name']: column['nullable'] for column in sa.inspect(connection).get_columns(table.name)}
            assert columns == {column.name: column.nullable for column in table.columns}
        yield connection
        for migration in reversed(migrations):
            migration.downgrade()
        assert not sa.inspect(connection).get_table_names()
    engine.dispose()


def _migration_check():
    import sqlalchemy as sa

    from open_webui.models.wilo import WiloEmployee, WiloItem

    with migrated(WiloEmployee, WiloItem) as connection:
        inspector = sa.inspect(connection)
        assert [key['column_names'] for key in inspector.get_unique_constraints('wilo_item')] == [['user_id', 'source_key']]
        assert [key['column_names'] for key in inspector.get_unique_constraints('wilo_employee')] == [['erp_employee_id']]


async def _check_setting():
    """Off, test and on. Everyone sees only the requests they received themselves."""
    async with World(mode=None) as w:
        assert (await w.request('GET', '/configs/wilo/requests', 'admin')).json() == {'mode': 'off'}
        for user in ('alice', None):
            assert (await w.request('GET', '/configs/wilo/requests', user)).status_code == 401
            assert (await w.request('POST', '/configs/wilo/requests', user, json={'mode': 'on'})).status_code == 401
        assert (await w.request('POST', '/configs/wilo/requests', 'admin', json={'mode': 'all'})).status_code == 422
        w.erp.assign(1, '101', START - 8 * DAY, 'Sudah lama')
        w.erp.assign(2, '101', START - 3 * DAY, 'Revisi invoice ukur ulang JKT')
        w.erp.assign(3, '101', START - DAY, 'Klaim barang hilang', creator='Budi')
        w.erp.assign(4, '101', START - 2 * DAY, 'Sudah ditutup')
        w.erp.close(4, START - DAY)
        w.erp.assign(5, '102', START - HOUR, 'Milik Bob')
        w.erp.assign(6, '102', START - 2 * HOUR, 'Dibuat Alice untuk Bob', creator='alice', maker='101')
        assert await w.check() == set() and not await w.items() and await w.activity() is None

        # The test mode saves the list and shows it to nobody. Carol never started Wilo, so nothing reads for her.
        await w.mode('shadow')
        assert await w.check() == {'alice', 'bob'}
        assert await w.statuses() == {'2': 'open', '3': 'open', '4': 'done', 'v3_made:6': 'open'}
        assert set(await w.items('bob')) == {'5', '6'} and await w.employee('carol') is None
        assert await w.activity() is None and await w.line() is None

        await w.mode('on')
        shown = await w.activity()
        assert [(item['title'], item['person'], item['url']) for item in shown['open']] == [
            ('Revisi invoice ukur ulang JKT', 'Sari', 'https://work.wilopocargo.com/task/2/detail'),
            ('Klaim barang hilang', 'Budi', 'https://work.wilopocargo.com/task/3/detail'),
        ]
        assert shown['done_this_week'] == 1 and shown['checked_at'] == int(START.timestamp())
        assert shown['since'] == int((START - 7 * DAY).timestamp())
        assert await w.titles('bob') == ['Dibuat Alice untuk Bob', 'Milik Bob']
        # Nobody can ask for someone else's list, and an admin without Wilo has none.
        assert (await w.request('GET', '/chats/wilo/activity', 'admin')).status_code == 404
        assert (await w.request('GET', '/chats/wilo/activity', None)).status_code == 401
        # Last week's closed requests do not count as this week's.
        await w.check(datetime(2027, 1, 11, 9, 0, tzinfo=WIB))
        assert (await w.activity())['done_this_week'] == 0


async def _check_changes():
    """What V3 closes, reopens, moves or deletes between two checks."""
    async with World() as w:
        w.erp.assign(1, '101', START - 3 * DAY)
        w.erp.assign(2, '101', START - DAY)
        await w.check()
        later = START + NEXT
        # Closed by anyone counts as done, with V3's time. Reopening keeps the first start time.
        w.erp.close(1, START + timedelta(minutes=10))
        w.erp.assign(3, '101', START + timedelta(minutes=5), 'Buka dan tutup di antara dua pemeriksaan')
        w.erp.close(3, START + timedelta(minutes=15))
        assert await w.check(later) == {'alice', 'bob'}
        saved = await w.items()
        assert (saved['1'].status, saved['1'].done_at) == ('done', int((START + timedelta(minutes=10)).timestamp()))
        assert saved['3'].status == 'done'
        # A change made while the last check ran is read again.
        [closed] = [args for user, args in w.erp.calls if user == 'alice' and args['status'] == 'resolved']
        assert datetime.fromisoformat(closed['changed_since']) == START - HOUR
        first = saved['1'].started_at
        w.erp.reopen(1, later + timedelta(minutes=5))
        await w.check(later + NEXT)
        saved = await w.items()
        assert (saved['1'].status, saved['1'].done_at, saved['1'].started_at) == ('open', None, first)

        # Closed between the two reads of one check: V3 lists it as open and as closed. Closed is the newer answer.
        w.erp.between = lambda: w.erp.close(1, w.clock.now)
        await _due_now(w, 'alice')
        await w.check()
        w.erp.between = None
        assert (await w.statuses())['1'] == 'done'
        w.erp.reopen(1, w.clock.now)
        await w.check(w.clock.now + NEXT)

        # Deleted in V3, or given to a colleague: it leaves this list, and the colleague gets it.
        del w.erp.tasks['2']
        moved_at = w.clock.now + timedelta(minutes=10)
        w.erp.tasks['1'].update(owner='102', assigned_at=moved_at, updated_at=moved_at)
        await w.check(w.clock.now + 2 * NEXT)
        assert await w.statuses() == {'1': 'removed', '2': 'removed', '3': 'done'}
        assert (await w.items('bob'))['1'].started_at == int(moved_at.timestamp())

        # Every page is read.
        w.erp.page_size = 2
        for number in range(20, 25):
            w.erp.assign(number, '101', w.clock.now - timedelta(minutes=number))
        await w.check(w.clock.now + NEXT)
        assert len(await w.titles()) == 5


async def _check_made():
    """Requests an employee gave to someone else: who has them, how long, and when they are finished."""
    async with World() as w:
        notify = w.patches.enter_context(patch.object(w.work, 'send_native_push', new_callable=AsyncMock))
        w.erp.assign(1, '102', START - 2 * DAY, 'Ubah marking 102/WC-CONTOH', maker='101')
        w.erp.assign(2, None, START - DAY, 'Belum dibagi', maker='101')
        w.erp.assign(3, '102', START - 8 * DAY, 'Terlalu lama', maker='101')
        w.erp.assign(4, '101', START - DAY, 'Untuk diri sendiri', maker='101')
        w.erp.assign(5, '102', START - 3 * DAY, 'Revisi invoice', maker='101')
        w.erp.close(5, START - HOUR)
        w.erp.assign(6, '102', START - 6 * DAY, 'Selesai lebih dulu', maker='101')
        w.erp.close(6, START - 2 * DAY)
        await w.check()
        notify.assert_not_awaited()
        shown = await w.activity()
        assert [item['title'] for item in shown['open']] == ['Untuk diri sendiri'] and shown['done_this_week'] == 0
        assert [(item['title'], item['person'], item['done_at'] is None) for item in shown['made']] == [
            ('Ubah marking 102/WC-CONTOH', 'Bob', True), ('Belum dibagi', '', True),
            ('Revisi invoice', 'Bob', False), ('Selesai lebih dulu', 'Bob', False),
        ]
        assert shown['made'][0]['url'] == 'https://work.wilopocargo.com/task/1/detail'
        # Bob received them, so they are his work and not in his own list of requests.
        assert [item['title'] for item in (await w.activity('bob'))['made']] == []

        # The brief says what was finished since the brief before, then what still waits.
        assert (await w.line()).split('\n\n')[1].split('\n') == [
            'Dari permintaan yang kamu buat di V3 sejak 1 Jan, 1 baru selesai dan 2 belum selesai:',
            '- [Revisi invoice](https://work.wilopocargo.com/task/5/detail), sudah selesai',
            '- [Ubah marking 102/WC-CONTOH](https://work.wilopocargo.com/task/1/detail), di Bob, sudah 2 hari',
            '- [Belum dibagi](https://work.wilopocargo.com/task/2/detail), belum ada penerima, sejak kemarin',
        ]
        # Taking a finished request back makes it their own open work, and giving one away again does the opposite.
        w.erp.close(4, START)
        w.erp.close(1, START)
        await w.check(START + NEXT)
        assert notify.await_count == 1 and notify.await_args.args[0] == 'alice'
        assert notify.await_args.kwargs['route'] == 'activity' and 'marking' not in str(notify.await_args)
        shown = await w.activity()
        completed = next(item['id'] for item in shown['made'] if item['title'] == 'Ubah marking 102/WC-CONTOH')
        assert notify.await_args.kwargs['target'] == {'kind': 'request', 'id': completed, 'ids': [completed]}
        assert shown['done_this_week'] == 1 and shown['made'][-1]['done_at'] and shown['open'] == []
        for number, owner in ((1, '101'), (4, '102')):
            w.erp.reopen(number, w.clock.now)
            w.erp.tasks[str(number)].update(owner=owner, assigned_at=w.clock.now)
        await w.check(START + 2 * NEXT)
        shown = await w.activity()
        assert [item['title'] for item in shown['open']] == ['Ubah marking 102/WC-CONTOH'] and shown['done_this_week'] == 0
        assert [item['title'] for item in shown['made'] if not item['done_at']] == ['Belum dibagi', 'Untuk diri sendiri']
        assert 'Ubah marking 102/WC-CONTOH' not in [item['title'] for item in shown['made']]
        # Finished ones leave the list after a week.
        w.erp.close(2, w.clock.now)
        w.erp.close(4, w.clock.now)
        await w.check(datetime(2027, 1, 18, 9, 0, tzinfo=WIB))
        assert (await w.activity())['made'] == []
        assert notify.await_count == 1  # Not repeated and no alerts for closures too old to read.


async def _check_bad_answers():
    """An answer that is broken, incomplete or from an older ERP changes nothing, and no title reaches the log."""
    async with World() as w:
        w.erp.assign(1, '101', START - DAY)
        await w.check()
        before, checked_at = await w.statuses(), (await w.employee()).checked_at
        secret = 'Rahasia'  # Short, because the error cuts off long values.
        task = w.erp.item(9, {**w.erp.tasks['1'], 'name': secret}, 'created', '101')
        good = {'employee_id': '101', 'items': [], 'pagination': {'has_next': False}}
        log, records = logging.getLogger(w.work.__name__), []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(logging.Formatter().format(record))
        log.addHandler(handler)
        for broken in (
            lambda _args: {'isError': True, 'content': []},
            lambda _args: {'isError': True, 'content': [{'type': 'text', 'text': 'invalid parameters'}]},
            lambda _args: {'structuredContent': None},
            lambda _args: {'structuredContent': {key: value for key, value in good.items() if key != 'employee_id'}},
            lambda _args: {'structuredContent': {**good, 'pagination': {'has_next': True}}},
            lambda _args: {'structuredContent': {**good, 'pagination': {'has_next': True, 'next_cursor': 'again'}}},
            # Without the new fields, with another status than asked for, and for another employee in the second read.
            lambda _args: {'structuredContent': {**good, 'items': [{'name': secret}]}},
            lambda _args: {'structuredContent': {**good, 'items': [{**task, 'status': 'deleted'}]}},
            lambda args: {'structuredContent': {**good, 'items': [{**task, 'status': 'created'}] * (args['status'] == 'resolved')}},
            lambda args: {'structuredContent': {**good, 'employee_id': '101' if args['status'] == 'created' else '102'}},
        ):
            w.erp.answer = broken
            await _due_now(w, 'alice')
            assert await w.check() == {'alice'}
            assert await w.statuses() == before and (await w.employee()).checked_at == checked_at
        log.removeHandler(handler)
        assert len(records) == 10 and not any(secret in record or 'Traceback' in record for record in records), records


async def _check_access():
    """Saved titles stay visible only while V3 still lets this employee read them."""
    from open_webui.utils.mcp.client import MCPConnectionHTTPError

    async with World() as w:
        w.erp.assign(1, '101', START - 2 * DAY)
        w.erp.assign(2, '101', START - DAY)
        await w.check()
        titles = await w.titles()
        assert len(titles) == 2 and (await w.line()).startswith('Ada 2 permintaan')

        # ERP refusing the sign-in empties the session. Signing in again brings the same list back after a check.
        await w.sign_in(token={})
        shown = await w.activity()
        assert (shown['signed_in'], shown['listed'], shown['open'], shown['done_this_week']) == (False, False, [], 0)
        assert (await w.line()).startswith('Sambungan ERP kamu sudah berakhir.')
        w.clock.set(START + timedelta(minutes=5))
        await w.sign_in(token=SIGNED_IN)
        shown, told = await w.activity(), {}
        assert (shown['signed_in'], shown['listed'], shown['open']) == (True, False, [])
        # A brief without the list must not count as having told them what was finished.
        assert await w.line(told) is None and 'requests_at' not in told
        await w.check(START + NEXT)
        assert await w.titles() == titles

        # The preset no longer offers this employee ERP.
        w.grants['alice'] = {'id': 'wilo', 'info': {'meta': {'toolIds': []}}}
        assert await w.activity() is None and await w.line() is None
        w.grants['alice'] = MODEL

        def answer(text):
            return lambda _args: {'isError': True, 'content': [{'type': 'text', 'text': text}]}

        # Each way V3 can refuse hides the list at once. An outage does not. Both are tried again in five minutes,
        # because a proxy can refuse too.
        for change, hidden in (
            ({'refused': MCPConnectionHTTPError(403)}, True), ({'tools': [{'name': 'task_get'}]}, True),
            ({'answer': answer('not permitted')}, True), ({'answer': answer('unavailable')}, False),
            ({'refused': TimeoutError()}, False), ({'down': True}, False),
        ):
            with patch.multiple(w.erp, **change):
                await _due_now(w, 'alice')
                await w.check()
            assert await w.titles() == ([] if hidden else titles), change
            assert ((await w.line()) is None) == hidden, change
            assert 'alice' in await w.check(w.clock.now + timedelta(minutes=5)) and await w.titles() == titles, change

        # Someone V3 keeps refusing is read at the normal pace, or a minute after they open the chat.
        with patch.multiple(w.erp, refused=MCPConnectionHTTPError(403)):
            for wait in (5, 30, 30):
                await _due_now(w, 'alice')
                await w.check()
                assert (await w.employee()).next_check_at == w.clock.time() + wait * 60
        await w.work.check_soon('alice')
        assert (await w.employee()).next_check_at == w.clock.time() + 60


async def _check_absence():
    """After months away, only what is still kept is read. Every page of it would be more than the check allows."""
    async with World() as w:
        await w.check()
        for number in range(1100):
            w.erp.assign(number, '101', START + number * 3 * HOUR)
            w.erp.close(number, START + number * 3 * HOUR + HOUR)
        back = START + 138 * DAY
        assert 'alice' in await w.check(back) and (await w.employee()).checked_at == back.timestamp()
        # One was closed every three hours, until a day before.
        assert 0 <= w.work.KEEP_CLOSED_SECONDS // (3 * 3600) - len(await w.items()) <= 8


async def _check_schedule():
    """When V3 is read, and that it is never read twice at once."""
    from open_webui.utils import automations, wilo

    async with World() as w:
        assert await w.check() == {'alice', 'bob'}
        # Nothing is due again within half an hour. Two workers cannot both take the same employee.
        assert await w.check(START + timedelta(minutes=29)) == set()
        w.clock.set(START + NEXT)
        now = int(w.clock.time())
        assert sorted(await asyncio.gather(*(w.work._claim('alice', now) for _ in range(2)))) == [False, True]
        await _due_now(w, 'alice', 'bob')
        async with w.work._checking:
            assert await asyncio.wait_for(w.check(), timeout=5) == set()

        # An outage is tried again in five minutes, so it does not cost anyone the morning list.
        w.erp.down = True
        assert await w.check() == set()
        w.erp.down = False
        assert await w.check(w.clock.now + timedelta(minutes=4)) == set()
        assert await w.check(w.clock.now + timedelta(minutes=1)) == {'alice', 'bob'}

        # Switching the setting off stops a run that is already busy.
        await _due_now(w, 'alice', 'bob')
        with patch.object(w.work, 'requests_mode', AsyncMock(side_effect=['on', 'off'])):
            assert len(await w.check()) == 1
        await w.check()

        # An ended sign-in waits for the employee. Connecting again reads V3 a minute later, however often they look.
        await w.sign_in(token={})
        assert await w.check(w.clock.now + NEXT) == {'bob'}
        assert await w.check(w.clock.now + timedelta(minutes=6)) == set()
        await w.sign_in(token=SIGNED_IN)
        await w.check(w.clock.now + 4 * NEXT)
        await _due_now(w, 'alice')
        await w.sign_in(token={})
        await w.check()
        await _unchecked(w, 'alice')
        connected = {'erp': {'client_id': 'mcp:erp'}}
        await w.sign_in(token=SIGNED_IN)
        for seconds in (10, 40):
            w.clock.set(w.clock.now + timedelta(seconds=seconds))
            with patch.object(wilo, 'wilo_connections', return_value=connected):
                assert (await w.request('GET', '/chats/wilo/connections', 'alice')).json()['actions'] == []
            assert await w.check() == set()
        assert await w.check(w.clock.now + timedelta(seconds=20)) == {'alice'}
        with patch.object(wilo, 'wilo_connections', return_value=connected):
            await w.request('GET', '/chats/wilo/connections', 'alice')
        assert await w.check(w.clock.now + timedelta(seconds=90)) == set()

        # A paused employee, a lost preset, Sundays and nights are left alone.
        assert (await w.request('POST', '/chats/wilo/brief', 'bob', json={'enabled': False})).status_code == 200
        saturday = datetime(2027, 1, 9, 9, 0, tzinfo=WIB)
        assert await w.check(saturday) == {'alice'}
        assert (await w.request('POST', '/chats/wilo/brief', 'bob', json={'enabled': True})).status_code == 200
        w.grants['alice'] = None
        assert await w.check(saturday + NEXT) == {'bob'}
        w.grants['alice'] = MODEL
        for day, hour in ((10, 9), (11, 6), (11, 18)):
            assert await w.check(datetime(2027, 1, day, hour, 0, tzinfo=WIB)) == set()

        # The background scheduler runs it.
        ran = asyncio.Event()
        with (
            patch.object(w.work, 'check_due_requests', AsyncMock(side_effect=lambda _app: ran.set())),
            patch.object(wilo, 'claim_due_wilo_briefs', AsyncMock(return_value=[])),
        ):
            scheduler = asyncio.create_task(automations.scheduler_worker_loop(w.app))
            try:
                await asyncio.wait_for(ran.wait(), timeout=5)
            finally:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)


async def _check_accounts():
    """Whose requests are saved, and when they are deleted."""
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.models.users import Users
    from open_webui.utils.mcp.client import MCPConnectionHTTPError
    from sqlalchemy import delete

    async with World() as w:
        w.erp.assign(1, '101', START - DAY, 'Milik Alice')
        w.erp.assign(2, '102', START - DAY, 'Milik Bob')
        # Each signed in to V3 as the other. Signing in correctly later must not leave the wrong titles behind.
        w.erp.employees.update(alice='102', bob='101')
        await w.check()
        assert (await w.titles('alice'), await w.titles('bob')) == (['Milik Bob'], ['Milik Alice'])
        w.erp.employees.update(alice='101', bob='102')
        await w.check(START + NEXT)
        assert not await w.items('alice') and not await w.items('bob')
        for _ in range(2):
            await _due_now(w, 'alice', 'bob')
            await w.check()
        assert (await w.titles('alice'), await w.titles('bob')) == (['Milik Alice'], ['Milik Bob'])

        # One V3 login serves one account. An account nobody uses any more gives it up after a week.
        w.erp.employees['bob'] = '101'
        for _ in range(2):
            await _due_now(w, 'bob')
            await w.check()
        assert not await w.items('bob') and await w.titles() == ['Milik Alice']
        # A refusal is not a week of silence, so the other account does not get the login.
        await _due_now(w, 'alice')
        with patch.multiple(w.erp, refused=MCPConnectionHTTPError(403)):
            await w.check()
        await _due_now(w, 'bob')
        assert await w.check() == {'bob'} and not await w.items('bob')
        await _due_now(w, 'alice')
        assert await w.check() == {'alice'} and await w.titles() == ['Milik Alice']
        # While Wilo is paused nobody checks whether V3 still shows her these titles, so after two days they are hidden.
        assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})).status_code == 200
        checked = w.clock.now
        for hours, titles in ((47, ['Milik Alice']), (49, [])):
            w.clock.set(checked + hours * HOUR)
            assert await w.titles() == titles, hours
        await w.check(START + 6 * DAY)
        assert not await w.items('bob') and len(await w.items()) == 1
        w.erp.assign(1, '101', START + 5 * DAY, 'Milik Alice')
        await w.check(START + 10 * DAY)
        assert not await w.items('alice') and await w.titles('bob') == ['Milik Alice']

    async with World() as w:
        # Alice used Bob's V3 login, paused Wilo and signed in as herself. His titles go at once, not at a next check.
        assert (await w.request('POST', '/chats/wilo/brief', 'bob', json={'enabled': False})).status_code == 200
        w.erp.assign(2, '102', START - DAY, 'Milik Bob')
        w.erp.employees['alice'] = '102'
        await w.check()
        assert await w.titles() == ['Milik Bob']
        assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})).status_code == 200
        w.erp.employees['alice'] = '101'
        w.clock.set(START + timedelta(minutes=5))
        await w.sign_in(token=SIGNED_IN)
        assert await w.titles() == []

    async with World() as w:
        for user, employee in (('alice', '101'), ('bob', '102')):
            w.erp.assign(f'1{employee}', employee, START - DAY, f'Terbuka {user}')
            w.erp.assign(f'2{employee}', employee, START - DAY, f'Selesai {user}')
            w.erp.close(f'2{employee}', START - HOUR)
        await w.check()
        # Closed requests go after 120 days, also while Wilo is paused or switched off, and at night.
        for user in ('alice', 'bob'):
            assert (await w.request('POST', '/chats/wilo/brief', user, json={'enabled': False})).status_code == 200
        await w.mode('off')
        await w.check(START + 119 * DAY)
        assert set(await w.items()) == {'1101', '2101'}
        await w.check(START + 121 * DAY + 12 * HOUR)
        assert not await w.items() and not await w.items('bob')

    async with World() as w:
        for number, employee in ((1, '101'), (2, '102')):
            w.erp.assign(number, employee, START - DAY)
        await w.check()
        await Users.delete_user_by_id('alice')
        assert not await w.items('alice') and await w.employee('alice') is None
        assert set(await w.items('bob')) == {'2'} and await w.employee('bob')
        async with w.db() as db:
            assert not await db.get(Chat, _wilo_chat_id('alice'))
            await db.execute(delete(Chat).where(Chat.id == _wilo_chat_id('bob')))
            await db.commit()
        # Deleting Wilo's chat deletes what was saved for it, within the hour.
        await w.check(START + 2 * HOUR)
        assert not await w.items('bob') and await w.employee('bob') is None


async def _check_brief():
    """The list opens the morning brief, reaches people who connected only ERP, and survives a failing Google or model."""
    from open_webui.models.chat_messages import ChatMessages
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.utils import wilo, wilo_summary

    chat_id = _wilo_chat_id('alice')
    google = {'gmail': {'access_token': 'fixture', 'client_id': 'mcp:gmail'}}

    async def summarized(*_args, activity, **_kwargs):
        activity['result'] = 'posted'
        return 'Balas email vendor.'

    async def failed(*_args, activity, **_kwargs):
        activity['result'] = 'unavailable'

    async with World() as w:
        async def deliver(summary=None, sources=None):
            """Run the brief that is due now. Returns the new message, if any, and the chat's data."""
            before = set(await ChatMessages.get_messages_map_by_chat_id(chat_id) or {})
            claims = dict(await wilo.claim_due_wilo_briefs(w.clock.time_ns()))
            with (
                patch.object(wilo, 'wilo_connections', return_value=sources or {}),
                patch.object(wilo_summary, 'summarize', side_effect=summary or AssertionError('No Google source')),
            ):
                await wilo.execute_wilo_brief(w.app, chat_id, claims[chat_id])
            messages = await ChatMessages.get_messages_map_by_chat_id(chat_id) or {}
            new = [message['content'] for key, message in messages.items() if key not in before]
            assert len(new) <= 1
            async with w.db() as db:
                return new[0] if new else None, (await db.get(Chat, chat_id)).meta

        async def brief(day, *, hour=7, minute=30, check=True, **kwargs):
            """That day's brief, after the check at 07.00."""
            if check:
                await w.check(datetime(2027, 1, day, 7, 0, tzinfo=WIB))
            w.clock.set(datetime(2027, 1, day, hour, minute, 5, tzinfo=WIB))
            async with w.db() as db:
                (await db.get(Chat, chat_id)).wilo_next_brief_at = w.clock.time_ns() - NS
                await db.commit()
            return await deliver(**kwargs)

        async def first_brief(at, **kwargs):
            """Open the chat with Google connected and the first summary still due."""
            w.clock.set(at)
            with patch.object(wilo, 'wilo_connections', return_value=google):
                assert (await w.request('GET', '/chats/wilo/connections', 'alice')).status_code == 200
            w.clock.set(at + timedelta(seconds=10))
            return await deliver(sources=google, **kwargs)

        # Titles are written by colleagues. They must show as typed and never become links, HTML or formatting.
        for number, name in enumerate((
            'Paling lama', '1. [klik](https://jahat.test) <b>x</b>', 'www.jahat.test *tebal* _miring_', '102, 2',
            'Ubah marking 102/WC-CONTOH', 'Keenam', 'Ketujuh',
        ), 1):
            w.erp.assign(number, '101', START - 2 * DAY + number * HOUR, name, creator='Sari @ops')
        await w.check()

        # A first summary that fails runs again each time the chat opens. It must not repeat the list each time.
        for minutes in (5, 10):
            assert (await first_brief(START + timedelta(minutes=minutes), summary=failed))[0] is None

        content, meta = await brief(9)
        lines = content.split('\n')
        assert lines[0] == 'Ada 7 permintaan yang belum selesai di V3 (yang masuk sebelum 1 Jan tidak dihitung):'
        assert len(lines) == 7 and lines[-1] == '- 2 lainnya di Aktivitas'
        assert lines[1] == '- [Paling lama](https://work.wilopocargo.com/task/1/detail), dari Sari \\@ops, sudah 3 hari'
        # The chat would read [102, 2] as a citation.
        assert lines[4].startswith('- [Permintaan 102, 2](https://work.wilopocargo.com/task/4/detail)')
        assert lines[5].startswith('- [Ubah marking 102/WC-CONTOH](https://work.wilopocargo.com/task/5/detail)')
        assert content.count('[') == content.count('](https://work.wilopocargo.com/task/') == 5
        active = re.sub(r'\\.', '', content.replace('https://work.wilopocargo.com/task/', ''))
        assert not re.search(r'[\\`*_{}<>#$&@^|~!=+]|://|www\.', active), active
        # A list alone must not use up the first brief that connecting Gmail later starts.
        assert meta['wilo_activity']['result'] == 'posted' and meta.get('wilo_first_brief_pending') is True

        # On Sunday nothing is checked, so the first summary neither shows an old list nor blames V3 for it.
        assert (await first_brief(datetime(2027, 1, 10, 10, 0, tzinfo=WIB), summary=failed))[0] is None
        # The same goes for the time before the first retry of the day and after its last check.
        for hour, minute in ((7, 5), (18, 5)):
            w.clock.set(datetime(2027, 1, 11, hour, minute, tzinfo=WIB))
            assert await w.line() is None
        content, meta = await brief(11, sources=google, summary=failed)
        assert content.startswith('Ada 7 permintaan') and meta['wilo_activity']['result'] == 'partial'
        content, meta = await brief(12, sources={'gmail': {'client_id': 'mcp:gmail', 'action': 'reconnect'}})
        assert content.startswith('Ada 7 permintaan') and meta['wilo_activity']['result'] == 'partial'
        content, meta = await brief(16, sources={'gmail': {'client_id': 'mcp:gmail', 'action': 'connect'}})
        assert meta['wilo_activity']['result'] == 'posted' and meta.get('wilo_first_brief_pending') is True
        content, _ = await first_brief(datetime(2027, 1, 17, 10, 0, tzinfo=WIB), summary=summarized)
        assert content == 'Balas email vendor.'

        # With Google connected, the list comes first and the summary follows.
        content, meta = await brief(18, sources=google, summary=summarized)
        assert content.startswith('Ada 7 permintaan') and content.endswith('\n\nBalas email vendor.')
        assert meta['wilo_activity']['result'] == 'posted' and 'wilo_first_brief_pending' not in meta

        # Access can end while the summary is being written. No title may be posted after that.
        async def signed_out(*args, **kwargs):
            await w.sign_in(token={})
            return await summarized(*args, **kwargs)

        async def removed(*args, **kwargs):
            w.grants['alice'] = None
            return await summarized(*args, **kwargs)

        content, _ = await brief(19, sources=google, summary=signed_out)
        assert content.startswith('Sambungan ERP kamu sudah berakhir.') and content.endswith('\n\nBalas email vendor.')
        assert 'Paling lama' not in content
        await w.sign_in(token=SIGNED_IN)
        assert (await brief(20, sources=google, summary=removed))[0] is None
        w.grants['alice'] = {**MODEL}

        # An old list is never presented as today's. After a week without V3, the brief stops mentioning it.
        content, _ = await brief(21, check=False)
        assert content == 'Aku belum bisa cek permintaan di V3 hari ini. Data terakhir ada di Aktivitas.'
        # After two days the list itself is hidden too, so the brief no longer points to it.
        assert (await brief(23, check=False))[0] == 'Aku belum bisa cek permintaan di V3 hari ini.'
        assert (await brief(29, check=False))[0] is None and await w.titles() == []

        # With nothing open there is nothing to say.
        for number in range(1, 8):
            w.erp.close(number, datetime(2027, 1, 29, 8, 0, tzinfo=WIB))
        assert (await brief(30))[0] is None
        shown = await w.activity()
        assert (shown['signed_in'], shown['open'], shown['done_this_week']) == (True, [], 7)

    async with World() as w:
        # Each finished request is named in one brief: the first with a list after it was closed.
        def finished(content):
            return re.findall(r'\[Buatan (\d)\]\S+, sudah selesai', content)

        for number in range(1, 5):
            w.erp.assign(number, '102', START - DAY, f'Buatan {number}', maker='101')
        content, _ = await brief(11)
        assert content.startswith('Dari permintaan yang kamu buat di V3 sejak 4 Jan, 4 belum selesai:')
        # One is closed between the check and the brief. V3 is down the next morning, and the brief after that is late.
        w.erp.close(4, datetime(2027, 1, 11, 7, 10, tzinfo=WIB))
        w.erp.close(1, datetime(2027, 1, 11, 10, 0, tzinfo=WIB))
        w.erp.down = True
        assert (await brief(12))[0].startswith('Aku belum bisa cek')
        w.erp.down = False
        w.erp.close(2, datetime(2027, 1, 13, 8, 0, tzinfo=WIB))
        await w.check(datetime(2027, 1, 13, 9, 50, tzinfo=WIB))
        assert finished((await brief(13, hour=10, check=False))[0]) == ['2', '1', '4']
        assert finished((await brief(14))[0]) == []
        # Nothing is lost while Wilo is paused either.
        w.erp.close(3, datetime(2027, 1, 14, 10, 0, tzinfo=WIB))
        assert finished((await brief(19))[0]) == ['3']


async def _due_now(w, *user_ids):
    await _set_employee(w, user_ids, next_check_at=0)


async def _unchecked(w, *user_ids):
    await _set_employee(w, user_ids, checked_at=None)


async def _set_employee(w, user_ids, **values):
    from open_webui.models.wilo import WiloEmployee
    from sqlalchemy import update

    async with w.db() as db:
        await db.execute(update(WiloEmployee).where(WiloEmployee.user_id.in_(user_ids)).values(**values))
        await db.commit()


async def _check():
    from open_webui.internal.db import async_engine

    for check in (
        _check_setting, _check_changes, _check_made, _check_bad_answers, _check_access, _check_absence, _check_schedule,
        _check_accounts, _check_brief,
    ):
        await check()
    await async_engine.dispose()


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
