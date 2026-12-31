"""Real follow-up writes and scheduler delivery in an isolated workspace."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def test_wilo_reminders():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from test_wilo_work import HOUR, START, World

    from open_webui.internal.db import async_engine
    from open_webui.models.chats import Chats, _wilo_chat_id
    from open_webui.utils import wilo_reminders as reminders
    from open_webui.utils.automations import _build_request

    async with World(mode=None) as w:
        w.patches.enter_context(patch.object(reminders, 'time', w.clock.time))
        now = int(w.clock.time())

        async def change(data, status=200, user='alice'):
            response = await w.request('POST', '/chats/wilo/activity', user, json=data)
            assert response.status_code == status, response.text
            return response.json().get('items')

        async def messages(user='alice'):
            history = (await Chats.get_chat_by_id(_wilo_chat_id(user))).chat['history']
            return [m['content'] for m in history['messages'].values() if m['content'].startswith('Pengingat yang')]

        for value in (False, 0, now, now - 1, 'besok', str(now + 60), 10**20):
            await change({'text': 'Cek', 'remind_at': value}, 422)
        [first] = await change({'text': 'Cek [nota]', 'remind_at': now + 60})
        assert first['created_at'] == now and first['source'] == 'personal'
        await change({'text': 'Cek [nota]', 'remind_at': now + 300}, 409)
        await change({'id': first['id'], 'remind_at': now + 30}, 404, 'bob')
        await change({'id': first['id'], 'remind_at': now + 7200})
        second = (await change({'text': 'Kirim laporan', 'remind_at': now + 120}))[-1]
        await change({'id': second['id'], 'done': True})
        await change({'id': second['id'], 'remind_at': now + 180}, 409)
        await change({'id': second['id'], 'done': False})
        removed = (await change({'text': 'Hapus', 'remind_at': now + 180}))[-1]
        await change({'remove': removed['id']})
        await change({'id': second['id'], 'remind_at': now + 300})
        await change({'id': second['id'], 'remind_at': None})
        w.clock.set(START + HOUR)
        await reminders.deliver_reminders(w.app)
        assert not await messages()
        await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})
        w.clock.set(START + 2 * HOUR)
        await reminders.deliver_reminders(w.app)
        assert not await messages()
        await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': True})
        with patch.object(reminders, 'has_active_runs', return_value=True):
            await reminders.deliver_reminders(w.app)
        assert not await messages()
        w.clock.set(START + 3 * HOUR)
        grant = w.grants.pop('alice')
        await reminders.deliver_reminders(w.app)
        assert not await messages()
        w.grants['alice'] = grant
        w.clock.set(START + 4 * HOUR)
        await asyncio.gather(*(reminders._deliver(_build_request(w.app), 'alice') for _ in range(2)))
        await reminders.deliver_reminders(w.app)
        assert await messages() == ['Pengingat yang kamu pasang:\n\n- Cek (nota)']
        assert not await messages('bob')
        response = await w.request('GET', '/chats/wilo/activity', 'alice')
        assert response.json()['items'][0]['reminded_at'] == int(w.clock.time())
        assert response.json()['items'][0]['remind_at'] is None
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='wilo-reminders-') as directory:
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
        asyncio.run(_check())
