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

        self.actions, self.answer, self.sent = wilo_actions, [{'type': 'text', 'text': 'Tersimpan'}], []

        async def send(client, audience, tool, arguments, approval_id):
            assert (client, audience) == ('client', 'https://erp.test/mcp')
            # It is on record before it leaves, so a crash right now cannot hide it.
            self.sent.append((approval_id, (await self.rows())[approval_id].status))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        for name, value in (('call_approved_write', send), ('time', self.clock.time)):
            self.patches.enter_context(patch.object(wilo_actions, name, value))
        return self

    async def rows(self):
        from open_webui.models.wilo import WiloAction
        from sqlalchemy import select

        async with self.db() as db:
            return {row.id: row for row in await db.scalars(select(WiloAction))}

    async def act(self, tool='task_close', arguments=CLOSE, user='alice'):
        return await self.actions.run_action(user, 'client', ('erp', tool, 'https://erp.test/mcp', None), arguments)

    async def listed(self, user='alice'):
        """What Aktivitas shows."""
        response = await self.request('GET', '/chats/wilo/activity?teams=true', user)
        assert response.status_code == 200, response.text
        return [(row['title'], row['status']) for row in response.json()['actions']]


def _migration_check():
    from open_webui.models.wilo import WiloAction

    with migrated(WiloAction):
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

        # The newest ten of the last two weeks.
        for number in range(12):
            w.clock.set(w.clock.now + HOUR / 60)
            await w.act(arguments={**CLOSE, 'task': f'Nomor {number}'})
        assert [title for title, _ in await w.listed()] == [f'Tutup tugas Nomor {number}' for number in range(11, 1, -1)]
        w.clock.set(START + 15 * DAY)
        assert await w.listed() == [] and len(await w.rows()) == 16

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
