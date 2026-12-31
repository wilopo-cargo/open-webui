"""Exercise the mobile work list with the real completion pipeline and a disposable database."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def test_wilo_thread_list():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def check():
    from test_wilo_threads import ANSWER, JOB, REPORT, TITLE, Office, call

    from open_webui.internal.db import async_engine
    from open_webui.models.chats import Chat

    async with Office() as office:
        async with asyncio.timeout(45):
            async def listing(user='alice'):
                response = await office.request('GET', '/chats/wilo/threads', user)
                assert response.status_code == 200, response.text
                assert response.headers['cache-control'] == 'no-store'
                return response.json()['threads']

            assert (await office.request('GET', '/chats/wilo/threads')).status_code in (403, 404, 409)
            async with office.db() as db:
                for chat_id in office.wilo.values():
                    chat = await db.get(Chat, chat_id)
                    chat.wilo_next_brief_at = 0
                    chat.meta = {**chat.meta, 'wilo_opted_in_at': 1}
                await db.commit()
            response = await office.client.get('/api/v1/chats/wilo/threads', headers={
                'x-test-user': 'alice', 'x-test-auth': 'api_key',
            })
            assert response.status_code in (401, 403, 404)
            release = asyncio.Event()
            job = await office.hand_over(release, REPORT, task=JOB, title=TITLE)
            thread = job['thread_id']
            result_url = f'/chats/wilo/threads/{thread}/result'
            try:
                [running] = await listing()
                assert running['id'] == thread and running['status'] == 'running' and running['result'] == ''
                for user in ('admin', 'bob'):
                    assert await listing(user) == []
                    assert (await office.request('GET', result_url, user)).status_code == 404
                    assert (await office.request('GET', f'/chats/{thread}', user)).status_code == 404
            finally:
                release.set()
            await office.finished(job)
            await office.came_back()
            [done] = await listing()
            assert done == {'id': thread, 'title': TITLE, 'status': 'done', 'updated_at': done['updated_at'], 'result': ANSWER}
            # A new turn in the same thread replaces the recent result but not the original card.
            office.says[thread] = ['INV-2.']
            reply = await office.write('Yang mana?', chat=thread)
            assert (await listing())[0]['result'] == 'INV-2.'
            assert (await office.card(job))['status'] == 'done'
            assert (await office.request('GET', result_url)).json()['result'] == ANSWER
            update = office.chats.upsert_message_to_chat_by_id_and_message_id
            await update(thread, reply['id'], {'done': False, 'output': [
                {'type': 'function_call', 'call_id': 'ask', 'status': 'requires_approval'},
            ]})
            [waiting] = await listing()
            assert waiting['status'] == 'waiting' and not waiting['result']
            await update(thread, reply['id'], {'done': False, 'output': []})
            await office.age(thread, 65)
            assert (await listing())[0]['status'] == 'stopped'
            await update(thread, reply['id'], {'done': True, 'error': {'content': 'secret'}})
            [failed] = await listing()
            assert failed['status'] == 'failed' and not failed['result'] and 'secret' not in str(failed)
            await office.request('POST', f'/chats/{thread}/archive')
            assert await listing() == []
            assert (await office.request('GET', result_url)).status_code == 404

            # A mobile client can close and resume a decision by stored IDs.
            parent = office.wilo['alice']
            office.says[parent] = [call('erp_task_close'), 'Tidak jadi ditutup.']
            pending = asyncio.create_task(office.write('Tutup task 81'))

            async def approval():
                from open_webui.utils.session_records import has_pending_tool_approval

                data = (await office.request('GET', f'/chats/{parent}')).json()
                history = data['chat']['history']
                message = history['messages'][history['currentId']]
                if not data['run_ids'] and has_pending_tool_approval(message.get('output')):
                    return message

            message = await office.until(approval, bool)
            decision = next(item for item in message['output'] if item.get('name') == 'erp_task_close')
            resolve = f'/chats/{parent}/messages/{message["id"]}/resolve'
            body = {'call_id': decision['call_id'], 'action': 'reject'}
            assert (await office.request('POST', resolve, 'admin', json=body)).status_code == 404
            assert (await office.request('POST', resolve, json=body)).status_code == 200
            finished = await pending
            assert finished['id'] == message['id'] and 'Tidak jadi ditutup.' in str(finished['output'])
            assert 'task_close' not in office.erp.calls

            # A marker without the private parent relationship is not a Wilo thread.
            async with office.db() as db:
                for index in range(18):
                    db.add(Chat(
                        id=f'chat-{index}', user_id='alice', title=f'Job {index}', chat={},
                        created_at=index, updated_at=index, archived=False,
                        meta={
                            'wilo_thread': True, 'wilo_private': index != 16,
                            'parent_chat_id': office.wilo['bob' if index == 17 else 'alice'],
                        },
                    ))
                await db.commit()
            assert [row['id'] for row in await listing()] == [f'chat-{i}' for i in range(15, 0, -1)]
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-thread-list-') as directory:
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
            'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false', 'ENABLE_TOOL_SERVERS': 'true', 'ENABLE_OTEL': 'false',
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '', 'GLOBAL_LOG_LEVEL': 'ERROR',
        })
        asyncio.run(check())
