"""What people let a chat do in V3: every action is on record before it leaves, and says what became of it."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_work import DAY, HOUR, START, World, migrated  # noqa: E402

CLOSE = {'task_id': '9', 'task': 'Revisi  marking'}
FOLLOW_UP = {'lead_id': '7', 'lead': 'Budi', 'action_type_id': '1', 'action_type': 'Call', 'note': 'x', 'result_status': 'Deal'}


def test_wilo_actions():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Desk(World):
    """Alice approves actions. ERP answers with whatever `answer` is, or raises it."""

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.utils import wilo_actions

        self.actions, self.answer, self.sent, self.proofs = wilo_actions, [{'type': 'text', 'text': 'Tersimpan'}], [], []
        self.calls = 0

        async def send(client, audience, tool, arguments, approval_id, rule=None):
            assert (client, audience) == ('client', 'https://erp.test/mcp')
            # It is on record before it leaves, so a crash right now cannot hide it.
            self.sent.append((approval_id, (await self.rows())[approval_id].status))
            self.proofs.append(rule)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        for name, value in (('call_approved_write', send), ('time', self.clock.time), ('datetime', self.clock.datetime())):
            self.patches.enter_context(patch.object(wilo_actions, name, value))
        return self

    async def rows(self):
        from open_webui.models.wilo import WiloAction
        from sqlalchemy import select

        async with self.db() as db:
            return {row.id: row for row in await db.scalars(select(WiloAction))}

    async def act(self, tool='task_close', arguments=CLOSE, user='alice', rule=None, call=None):
        self.calls += 1
        target = ('erp', tool, 'https://erp.test/mcp', None)
        return await self.actions.run_action(user, 'client', target, arguments, call or f'message:{self.calls}', rule)

    async def set_rule(self, tool='task_close', daily_max=2, days=30, user='alice', auth='jwt'):
        body = {'tool': tool, 'daily_max': daily_max, 'days': days}
        headers = {'x-test-user': user, 'x-test-auth': auth}
        return (await self.client.request('POST', '/chats/wilo/rules', headers=headers, json=body)).status_code

    async def usable(
        self, tool='task_close', user='alice', chat=None, allowed=True, human=True, said='tutup revisi marking', arguments=CLOSE
    ):
        from open_webui.models.chats import _wilo_chat_id

        metadata = {
            'user_id': user, 'chat_id': chat or _wilo_chat_id(user), 'human': human,
            'user_message': said and {'role': 'user', 'content': said},
        }
        definition = {'_meta': {'wilopocargo.com/rule-allowed': allowed}}
        return await self.actions.usable_rule(metadata, tool, definition, arguments)

    async def saved_rule(self):
        from open_webui.models.wilo import WiloRule
        from sqlalchemy import select

        async with self.db() as db:
            return await db.scalar(select(WiloRule).where(WiloRule.user_id == 'alice'))

    async def rules(self, user='alice'):
        view = (await self.request('GET', '/chats/wilo/activity?teams=true', user)).json()['rules']
        return view and (
            [(rule['tool'], rule['daily_max'], rule['until'], rule['used']) for rule in view['rules']],
            [(offer['tool'], offer['times']) for offer in view['offers']],
        )

    async def listed(self, user='alice'):
        """What Aktivitas shows."""
        response = await self.request('GET', '/chats/wilo/activity?teams=true', user)
        assert response.status_code == 200, response.text
        return [(row['title'], row['status']) for row in response.json()['actions']]


def _migration_check():
    from open_webui.models.wilo import WiloAction, WiloRule

    for model in (WiloAction, WiloRule):
        with migrated(model):
            pass


async def _check_actions():
    from open_webui.utils.erp_mcp import ERPWriteRefused, ERPWriteUnknown

    async with Desk() as w:
        await w.check()
        assert await w.listed() == []
        assert await w.act() == w.answer
        [(id, status)] = w.sent
        assert status == 'unknown' and (await w.rows())[id].arguments == CLOSE
        # Their list of requests is read again right away, instead of in half an hour.
        assert (await w.employee()).next_check_at == int(w.clock.time())
        await w.check()

        # ERP says no, or nobody knows. The model hears it as it is, and nothing tries again.
        for error, tool, arguments in (
            (ERPWriteRefused('Tugas ini sudah ditutup.'), 'lead_followup_log', FOLLOW_UP),
            (ERPWriteUnknown('ERP did not confirm this.'), 'task_reassign', {**CLOSE, 'assignee_id': '', 'assignee': ''}),
        ):
            w.clock.set(w.clock.now + HOUR / 60)
            w.answer = error
            try:
                await w.act(tool, arguments)
                raise AssertionError(tool)
            except type(error) as heard:
                assert heard is error
        assert len(w.sent) == 3 and await w.listed() == [
            ('Lepas PIC dari tugas Revisi marking', 'unknown'), ('Catat follow-up Budi', 'refused'),
            ('Tutup tugas Revisi marking', 'done'),
        ]
        assert await w.listed('bob') == []

        # ERP saved it. That Wilo cannot, must not sound as if it failed.
        w.answer = [{'type': 'text', 'text': 'Tersimpan'}]
        with patch.object(w.work, '_check_by', AsyncMock(side_effect=ValueError)):
            assert await w.act('task_create', {'name': 'Tagih', 'notes': 'x', 'assignee': 'Sari', 'assignee_id': '3'}) == w.answer

        # An old tab wrote the chat back, so the card of something that already ran was there again.
        await w.act(call='message:call')
        rows, sent = await w.rows(), len(w.sent)
        try:
            await w.act(call='message:call')
            raise AssertionError('It ran twice')
        except ERPWriteRefused as heard:
            assert 'already' in str(heard)
        assert len(w.sent) == sent and (await w.rows()).keys() == rows.keys()

        # The newest ten of the last two weeks.
        for number in range(12):
            w.clock.set(w.clock.now + HOUR / 60)
            await w.act(arguments={**CLOSE, 'task': f'Nomor {number}'})
        assert [title for title, _ in await w.listed()] == [f'Tutup tugas Nomor {number}' for number in range(11, 1, -1)]
        w.clock.set(START + 15 * DAY)
        assert await w.listed() == [] and len(await w.rows()) == 17

        # They go after 120 days, and with the account.
        await w.act()
        await w.work._forget(int((START + 121 * DAY).timestamp()))
        assert len(await w.rows()) == 1
        from open_webui.models.wilo import delete_wilo_work

        await w.act(user='bob')
        async with w.db() as db:
            await delete_wilo_work('alice', db)
            await db.commit()
        assert [row.user_id for row in (await w.rows()).values()] == ['bob']


async def _check_rules():
    """After a few approvals someone can skip the question, for a while and a few times a day."""
    from open_webui.models.config import Config
    from open_webui.models.wilo import WiloRule
    from open_webui.utils.erp_mcp import ERPWriteRefused, ERPWriteUnknown
    from sqlalchemy import select

    async with Desk() as w:
        for _ in range(3):
            await w.act()
        actions = (await w.request('GET', '/chats/wilo/activity?teams=true', 'alice')).json()['actions']
        assert [row['asked'] for row in actions] == [True] * 3
        # Off for everyone until an admin switches it on.
        assert await w.rules() is None and await w.set_rule() == 409 and await w.usable() is None
        form = {'team_id': '', 'rules': True}
        assert (await w.request('POST', '/configs/wilo/targets', 'alice', json=form)).status_code in (401, 403)
        assert (await w.request('POST', '/configs/wilo/targets', 'admin', json=form)).json()['rules'] is True
        assert await w.rules() == ([], [('task_close', 3)]) and await w.rules('bob') == ([], [])
        # Two approvals are not enough, nor three that V3 did not carry out. Another kind of action never qualifies.
        for answer in (w.answer, w.answer, ERPWriteRefused('x'), ERPWriteUnknown('x')):
            w.answer, keep = answer, w.answer
            try:
                await w.act('lead_followup_log', FOLLOW_UP)
            except ValueError:
                pass
            w.answer = [{'type': 'text', 'text': 'Tersimpan'}]
        assert await w.set_rule('lead_followup_log') == 409 and await w.set_rule(user='bob') == 409
        for tool, daily_max, days in (('task_reassign', 2, 30), ('task_close', 0, 30), ('task_close', 21, 30), ('task_close', 2, 91), ('task_close', 2, 0)):
            assert await w.set_rule(tool, daily_max, days) == 422, (tool, daily_max, days)
        # The AI cannot allow itself anything.
        assert await w.set_rule(auth='api_key') == 403 and await w.set_rule(auth='tunnel') == 403
        assert await w.usable() is None and await w.set_rule() == 200
        assert await w.rules() == ([('task_close', 2, '2027-02-07', 0)], [])

        # Only this person, themselves, this tool, in the chat of Wilo, and only if ERP agrees.
        rule = await w.usable()
        assert rule and [
            await w.usable(user='bob'), await w.usable('lead_followup_log', arguments={'lead': 'Revisi marking'}),
            await w.usable('task_reassign'), await w.usable(chat='another'), await w.usable(allowed=False),
            await w.usable(human=False),
        ] == [None] * 6
        # They have to name it. What the AI read somewhere else cannot do that for them.
        for said, name, named in (
            ('Tutup tugas REVISI yang tadi', 'Revisi  marking', True), ('tutup tugas yang tadi', 'Revisi marking', False),
            ('tugas saya apa saja?', 'Kirim ulang tugas dokumen', False), (None, 'Revisi marking', False),
            ('tutup (102/wc-contoh).', 'Ubah marking 102/WC-CONTOH ke 103/WC-CONTOH karena pelanggan pindah gudang', True),
            # Part of a code can belong to another one.
            ('tutup yang 102', 'Ubah marking 102/WC-CONTOH', False), ('tutup ABC-104-SEA', 'Klaim XYZ-104-AIR', False),
            ('tutup ubah marking karena pelanggan pindah gudang', 'Ubah marking 102/WC-CONTOH', False),
            ('ada 2 tugas?', 'Klaim 2 pcs', False), ('tutup', '', False), ('oke', 'A1', False),
        ):
            assert bool(await w.usable(said=said, arguments={'task': name})) is named, (said, name)
        w.clock.set(START + HOUR / 60)
        await w.act(rule=rule)
        assert w.proofs[-1] == {'id': rule.id, 'daily_max': '2', 'until': '2027-02-07'} and w.proofs[0] is None
        # What V3 refused does not count. After an answer that got lost, someone has to look first.
        for minute, (error, left) in enumerate(((ERPWriteRefused('x'), True), (ERPWriteUnknown('x'), False)), 2):
            w.clock.set(START + minute * HOUR / 60)
            w.answer = error
            try:
                await w.act(rule=rule)
            except ValueError:
                pass
            assert bool(await w.usable()) is left, error
        assert (await w.rules())[0][0][3] == 2
        # Tomorrow it can again, by the clock in Jakarta.
        assert await w.set_rule(daily_max=20) == 200 and await w.usable() is None and await w.set_rule() == 200
        rule = SimpleNamespace(id=(await w.saved_rule()).id, daily_max=2, until='2027-02-07')
        w.clock.set(START.replace(hour=23, minute=59))
        assert await w.usable() is None
        w.clock.set(START.replace(hour=0, minute=0) + DAY)
        assert await w.usable() and await w.usable('lead_followup_log', arguments={'lead': 'Revisi marking'}) is None
        w.answer = [{'type': 'text', 'text': 'Tersimpan'}]
        for _ in range(2):
            await w.act(rule=rule)

        # The brief says what happened without a question, once, and nothing about what they approved themselves.
        w.clock.set(START + DAY)
        assert await w.usable() is None
        await w.act(user='bob', rule=SimpleNamespace(id='of bob', daily_max=1, until='2027-02-07'))
        activity = {}
        line = await w.line(activity)
        assert line.endswith(
            'Yang sudah saya kerjakan di V3 tanpa tanya dulu (5):\n\n- Tutup tugas Revisi marking, selesai\n'
            '- Tutup tugas Revisi marking, ditolak V3\n- Tutup tugas Revisi marking, belum pasti, cek di V3\n'
            '- Tutup tugas Revisi marking, selesai\n- Tutup tugas Revisi marking, selesai'
        ), line
        w.clock.set(START + DAY + HOUR)
        assert 'tanpa tanya' not in (await w.line(activity) or '')
        w.clock.set(START + 2 * DAY)
        for _ in range(7):
            await w.act(rule=rule)
        line = await w.line(activity)
        assert 'tanpa tanya dulu (7)' in line and line.count('- Tutup tugas') == 5 and '- 2 lainnya di Aktivitas' in line
        response = await w.request('GET', '/chats/wilo/activity?teams=true', 'alice')
        assert [row['asked'] for row in response.json()['actions']] == [False] * 10

        # The switch stops all of them at once. Its owner stops only their own, and so does its last day.
        w.clock.set(START + 3 * DAY)
        async with w.db() as db:
            db.add(WiloRule(id='of bob', user_id='bob', tool='task_close', daily_max=1, until='2027-04-01'))
            await db.commit()
        assert await w.usable(user='bob') and [rule[1] for rule in (await w.rules())[0]] == [2]
        await Config.upsert({'wilo.rules': False})
        assert await w.usable(user='bob') is None and await w.usable() is None and await w.rules() is None
        assert await w.set_rule(daily_max=None) == 200
        await Config.upsert({'wilo.rules': True})
        assert await w.usable(user='bob') and await w.usable() is None and await w.set_rule(daily_max=5, days=1) == 200
        first = await w.usable()
        assert await w.set_rule(daily_max=6, days=1) == 200 and (await w.usable()).id != first.id
        w.clock.set(START.replace(hour=23, minute=59) + 4 * DAY)
        w.answer = ERPWriteUnknown('x')
        try:
            await w.act(user='bob')
        except ValueError:
            pass
        assert await w.usable(user='bob') is None and await w.usable()  # Only the one it happened to has to look.
        w.clock.set(START.replace(hour=0, minute=0) + 5 * DAY)
        assert await w.usable() is None and await w.rules() == ([], [('task_close', 3)])

        # An old one is removed, and all of them with the account.
        async def saved():
            async with w.db() as db:
                return sorted(await db.scalars(select(WiloRule.user_id)))

        for user in ('alice', 'bob', 'without Wilo'):
            async with w.db() as db:
                db.add(WiloRule(id=user, user_id=user, tool='lead_followup_log', daily_max=1, until='2027-04-01'))
                await db.commit()
        await w.work._forget(int(w.clock.time()) + 86400)
        assert await saved() == ['alice', 'bob', 'bob']  # Not the one that ended two days ago.
        from open_webui.models.wilo import delete_wilo_work

        async with w.db() as db:
            await delete_wilo_work('alice', db)
            await db.commit()
        assert await saved() == ['bob', 'bob']


def _check_titles():
    """What someone reads above the values. A name that is missing is ERP's to refuse."""
    from open_webui.utils.erp_mcp import ERP_WRITE_TOOLS
    from open_webui.utils.wilo_actions import _TITLES, action_title

    assert _TITLES.keys() == ERP_WRITE_TOOLS
    for tool, arguments, title in (
        ('customer_edit', {'customer': 'PT\n Contoh '}, 'Ubah data customer PT Contoh'),
        ('task_reassign', {'task': 'Revisi', 'assignee': 'Sari'}, 'Alihkan tugas Revisi ke Sari'),
        ('task_close', {'task': '{lead} %s'}, 'Tutup tugas {lead} %s'),
        ('task_close', {}, 'Tutup tugas '),
        ('revision_draft', {'customer': 'PT Contoh', 'items': '71:A\n72:B'}, 'Buat draf revisi harga PT Contoh, 2 item'),
        (
            'special_price_set', {'customer': 'PT Contoh', 'warehouse': 'Gudang 3', 'prices': 'Tas [1]: 0 → 9.000\nTopi [2]: 0 → 8.000'},
            'Ubah 2 harga khusus PT Contoh di Gudang 3',
        ),
        (
            'special_price_set', {'customer': 'PT Contoh', 'group': 'GRUP-Contoh', 'warehouse': 'Gudang 3', 'prices': 'Tas [1]: 0 → 9.000'},
            'Ubah 1 harga khusus GRUP-Contoh di Gudang 3',
        ),
    ):
        assert action_title(tool, arguments) == title, title


def _check_people():
    """Only a person's own session can approve. An API key or a token of an automation cannot."""
    from open_webui.utils.auth import is_human_session

    for auth_type, claims, human in (
        ('jwt', {}, True), ('jwt', {'typ': 'session'}, True), ('jwt', {'typ': 'automation'}, False), ('api_key', {}, False),
    ):
        request = SimpleNamespace(state=SimpleNamespace(auth_type=auth_type, claims=claims))
        assert is_human_session(request) is human, (auth_type, claims)


async def _check():
    from open_webui.internal.db import async_engine

    await _check_actions()
    await _check_rules()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-actions-') as directory:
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
        _check_titles()
        _check_people()
        asyncio.run(_check())
