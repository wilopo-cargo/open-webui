"""Check discovery against persisted switches without contacting Google or ERP."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def test_wilo_capabilities():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from open_webui.internal.db import async_engine
    from open_webui.models.config import Config
    from open_webui.utils import wilo
    from test_wilo_work import World

    erp = {'erp': {'client_id': 'hidden', 'action': 'reconnect'}}
    async with World(mode='shadow') as w:
        await Config.upsert({
            'wilo.team': 'team', 'wilo.threads': {'mode': 'shadow', 'testers': ['alice']},
            'wilo.blockers': True, 'wilo.tips': True, 'wilo.questions': True, 'wilo.rules': False,
        })

        async def status(user, sources):
            with patch.object(wilo, 'interactive_connections', return_value=sources):
                response = await w.request('GET', '/chats/wilo/connections', user)
            assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
            assert 'hidden' not in response.text
            return response.json()

        alice = await status('alice', erp)
        assert alice['connections'] == {'erp': 'reconnect'}
        flags = alice['capabilities']
        assert flags['activity'] and flags['threads'] and flags['questions']
        assert not any(flags[key] for key in ('requests', 'tips', 'blockers', 'rules'))
        await w.mode('on')
        bob = (await status('bob', erp))['capabilities']
        assert not bob['threads'] and bob['requests'] and bob['tips'] and bob['blockers']
        assert not (await status('alice', {}))['capabilities']['requests']
        await Config.upsert({'wilo.team': '', 'wilo.threads': {'mode': 'off'}})
        changed = (await status('alice', erp))['capabilities']
        assert not any(changed[key] for key in ('threads', 'tips', 'blockers'))
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='wilo-capabilities-') as directory:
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
