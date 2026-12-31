"""The registered Wilo tool saves the same private follow-up that Aktivitas edits and delivers."""

import asyncio
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def test_wilo_reminder_chat():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _check():
    from starlette.requests import Request

    from open_webui.internal.db import async_engine
    from open_webui.models.chat_messages import ChatMessages
    from open_webui.models.chats import Chats, _wilo_chat_id
    from open_webui.models.users import Users
    from open_webui.socket.main import sio
    from open_webui.utils import session_records, wilo_followups, wilo_reminders
    from open_webui.utils.json_codec import JSONCodec
    from open_webui.utils.tools import get_builtin_tools
    from test_wilo_work import HOUR, MODEL, START, World

    async with World(mode=None) as w:
        chat_id = _wilo_chat_id('alice')
        user = (await Users.get_user_by_id('alice')).model_dump()
        request = Request({'type': 'http', 'app': w.app, 'headers': []})
        callback = AsyncMock()
        push = AsyncMock()
        for target, name, value in (
            (session_records, 'time', SimpleNamespace(time=w.clock.time)),
            (wilo_followups, 'time', w.clock.time),
            (wilo_reminders, 'time', w.clock.time),
            (wilo_reminders, 'send_native_push', push),
        ):
            w.patches.enter_context(patch.object(target, name, value))

        async def saved_message(id, content, *, parent=None, role='user', **fields):
            await ChatMessages.upsert_message(id, chat_id, 'alice', {
                'content': content, 'role': role, 'parentId': parent, 'timestamp': int(w.clock.time()),
                'done': True, **fields,
            })

        async def registry(id, **overrides):
            return await get_builtin_tools(request, {
                '__metadata__': {
                    'chat_id': chat_id, 'model_id': 'wilo', 'user_message_id': id, 'human': True, **overrides,
                },
                '__user__': user, '__event_call__': callback,
            }, model=MODEL)

        async def tool(id, **kwargs):
            return await (await registry(id))['create_reminder']['callable'](**kwargs)

        async def activity(user='alice'):
            response = await w.request('GET', '/chats/wilo/activity', user)
            assert response.status_code == 200, response.text
            return response.json()['items']

        async def change(**data):
            response = await w.request('POST', '/chats/wilo/activity', 'alice', json=data)
            assert response.status_code == 200, response.text
            return response.json()['items']

        for override in ({'human': False}, {'automation_id': 'auto'}, {'chat_id': _wilo_chat_id('bob')}, {'model_id': 'other'}):
            assert 'create_reminder' not in await registry('friday', **override)
        request.state.internal = True
        assert 'create_reminder' not in await registry('friday')
        request.state.internal = False
        await saved_message('quote', 'Berikut isi email: ingetin gw cek laporan Jumat jam 10')
        args = {'text': 'cek laporan', 'day': 'Jumat', 'clock': 'jam 10'}
        assert (await tool('quote', **args))['status'] == 'unavailable'
        callback.assert_not_awaited()

        await saved_message('friday', 'ingetin gw cek laporan Jumat jam 10')
        callback.return_value = {'status': 'answered', 'answers': {'confirm': {'value': 'Simpan'}}}
        voice_tool = (await registry('friday', features={'voice': True}))['create_reminder']['callable']
        cancelled = await voice_tool(**args)
        assert cancelled['status'] == 'cancelled', cancelled
        assert not await activity()
        card = callback.await_args.args[0]['data']['questions'][0]
        assert 'Jumat, 8 Januari 2027 pukul 10.00 WIB' in card['question']
        assert not card['allow_other']

        await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})
        sio.emit.reset_mock()
        callback.return_value = {'status': 'answered', 'answers': {'confirm': {'option_index': 0}}}
        reminder = await tool('friday', **args)
        assert reminder['status'] == 'saved' and reminder['paused'] and 'dijeda' in reminder['message'], reminder
        assert 'dijeda' in callback.await_args.args[0]['data']['questions'][0]['options'][0]['description']
        [item] = await activity()
        assert item['id'] == reminder['id'] and item['remind_at'] == int((START + HOUR).timestamp())
        assert not await activity('bob')
        event = sio.emit.await_args
        assert event.args[1]['data']['type'] == 'chat:reload' and event.kwargs['room'] == 'user:alice'
        callback.reset_mock()
        assert (await tool('friday', **args))['status'] == 'existing'
        await saved_message('different', 'ingatkan aku cek laporan besok jam 10')
        assert (await tool('different', **{**args, 'day': 'besok'}))['status'] == 'not_saved'
        callback.assert_not_awaited()

        for mid, words, kwargs in (
            ('past', 'ingatkan aku cek nota Jumat jam 8', {'text': 'cek nota', 'day': 'Jumat', 'clock': 'jam 8'}),
            ('ambiguous', 'ingatkan aku cek nota besok atau lusa jam 10', {'text': 'cek nota', 'day': 'besok', 'clock': 'jam 10'}),
            ('abbreviated', 'ingatkan aku cek nota besok jam 10.45', {'text': 'cek nota', 'day': 'besok', 'clock': 'jam 10'}),
            ('timezone', 'ingatkan aku cek nota besok jam 10 WITA', {'text': 'cek nota', 'day': 'besok', 'clock': 'jam 10'}),
            ('notask', 'ingetin gw Jumat jam 10', {'day': 'Jumat', 'clock': 'jam 10'}),
        ):
            await saved_message(mid, words)
            assert (await tool(mid, **kwargs))['status'] == 'clarify'
        callback.assert_not_awaited()

        await saved_message('ask', 'ingatkan aku cek nota besok')
        clarification = await tool('ask', text='cek nota', day='besok')
        assert clarification == {'status': 'clarify', 'message': 'Jam berapa dalam WIB?'}
        await saved_message('reply', clarification['message'], parent='ask', role='assistant', output=[
            {'type': 'function_call', 'name': 'create_reminder', 'call_id': '1', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': '1', 'output': [{'type': 'input_text', 'text': JSONCodec.dumps(clarification)}]},
        ])
        await saved_message('answer', 'jam 7 malam', parent='reply')
        follow_up = await tool('answer', text='cek nota', day='besok', clock='jam 7 malam')
        assert follow_up['status'] == 'saved' and follow_up['when'] == 'Sabtu, 9 Januari 2027 pukul 19.00 WIB', follow_up

        await saved_message('expire', 'buat pengingat cek surel 1 menit lagi')

        async def late_tap(_event):
            w.clock.set(START + timedelta(minutes=1))
            return {'status': 'answered', 'answers': {'confirm': {'option_index': 0}}}

        callback.side_effect = late_tap
        late = await tool('expire', text='cek surel', after='1 menit lagi')
        assert late['status'] == 'clarify' and 'lewat' in late['message']
        callback.side_effect = None
        callback.reset_mock()
        digest_at = int((START + timedelta(days=1, hours=10)).timestamp())
        await change(text='Tugas 0', remind_at=digest_at)
        for i in range(1, 8):
            await change(text=f'Tugas {i}')
        await saved_message('over-limit', 'ingatkan aku cek surel 30 menit lagi')
        full = await tool('over-limit', text='cek surel', after='30 menit lagi')
        assert full['status'] == 'not_saved' and '10' in full['message']
        callback.assert_not_awaited()

        w.clock.set(START + HOUR)
        await wilo_reminders.deliver_reminders(w.app)
        push.assert_not_awaited()
        await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': True})
        await wilo_reminders.deliver_reminders(w.app)
        push.assert_awaited_once()
        assert push.await_args.kwargs == {'route': 'activity', 'target': {'kind': 'reminder', 'id': item['id']}}
        history = (await Chats.get_chat_by_id(chat_id)).chat['history']['messages']
        assert any(message['content'] == 'Pengingat yang kamu pasang:\n\n- cek laporan' for message in history.values())
        delivered = next(row for row in await activity() if row['id'] == item['id'])
        assert delivered['remind_at'] is None and delivered['reminded_at'] == int(w.clock.time())

        closed_at = int(w.clock.time())
        await change(id=item['id'], done=True)
        w.clock.set(START + 2 * HOUR)
        items = await change(id=item['id'], done=True)
        assert next(row for row in items if row['id'] == item['id'])['done_at'] == closed_at
        items = await change(id=item['id'], done=False)
        assert 'done_at' not in next(row for row in items if row['id'] == item['id'])

        w.clock.set(START + timedelta(days=1, hours=10))
        await wilo_reminders.deliver_reminders(w.app)
        history = (await Chats.get_chat_by_id(chat_id)).chat['history']['messages']
        [digest] = [
            mid for mid, message in history.items()
            if message['content'] == 'Pengingat yang kamu pasang:\n\n- cek nota\n- Tugas 0'
        ]
        assert push.await_args.kwargs == {'route': 'chat', 'target': {'kind': 'message', 'id': digest}}
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='wilo-reminder-chat-') as directory:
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
