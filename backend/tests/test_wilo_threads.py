"""Longer jobs in a thread: the real chat pipeline with a scripted model and a fake ERP, on a disposable database."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

API = '/api/v1'
TITLE = 'Rekap piutang PT Maju'
JOB = 'Rekap semua invoice PT Maju (ID 77) yang belum lunas. Selesai kalau ada total dan daftarnya.'
ANSWER = 'PT Maju masih punya 2 invoice, total Rp 10 juta.'
REPORT = f'{ANSWER}\n\n## Rincian\n\n| Invoice | Sisa |\n|---|---|\n| INV-1 | 4 juta |\n| INV-2 | 6 juta |'


def test_wilo_threads():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def call(name, **arguments):
    return name, arguments


class Erp:
    """What the app gets from a connected server. Only one of its tools says that it just reads."""

    instructions = None
    approval_required_tools = {'task_close'}
    tool_definitions = {
        'query_dataset': {'annotations': {'readOnlyHint': True}},
        'task_close': {'annotations': {'readOnlyHint': False}},
        'send_chat': {},
    }

    def __init__(self):
        self.calls = []

    async def call_tool(self, name, function_args):
        self.calls.append(name)
        return [{'type': 'text', 'text': '2 invoice, Rp 10 juta'}]

    async def disconnect(self):
        pass


class Office:
    """Alice tests threads, Bob uses Wilo without them. The model says what a test tells it to, chat by chat."""

    def __init__(self):
        self.erp, self.patches = Erp(), ExitStack()
        self.says = defaultdict(list)  # By chat. Threads that a test did not name take from ''.
        self.prompts = defaultdict(list)
        self.push = AsyncMock()

    async def __aenter__(self):
        import httpx
        from fastapi import HTTPException, Request
        import open_webui.main
        from open_webui.internal.db import Base, async_engine, get_async_db
        from open_webui.models.auths import Auth
        from open_webui.models.chats import Chats, _wilo_chat_id
        from open_webui.models.models import Model
        from open_webui.models.users import User, UserModel
        from open_webui.routers import chats
        from open_webui.socket.main import sio
        from open_webui.utils import chat, middleware, models as model_access, wilo_threads
        from open_webui.utils.auth import get_current_user, get_verified_user

        main = sys.modules['open_webui.main']  # The package has a function with this name.
        self.app, self.chats, self.db, self.following = main.app, Chats, get_async_db, wilo_threads._following
        async with async_engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
        users = {}
        async with get_async_db() as db:
            for id in ('alice', 'bob', 'admin'):
                values = {'id': id, 'name': id, 'email': f'{id}@example.test', 'role': 'admin' if id == 'admin' else 'user',
                          'last_active_at': 1, 'created_at': 1, 'updated_at': 1}
                users[id] = UserModel(**values)
                db.add(User(**values))
                db.add(Auth(id=id, email=f'{id}@example.test', password='fixture', active=True))
            db.add(Model(id='wilo', user_id='admin', base_model_id='base', name='Wilo', params={}, meta={}, is_active=True,
                         created_at=1, updated_at=1))
            await db.commit()

        def authenticated(request: Request):
            if not (user := users.get(request.headers.get('x-test-user'))):
                raise HTTPException(401)
            request.state.auth_type, request.state.claims = request.headers.get('x-test-auth', 'jwt'), {}
            return user

        self.app.dependency_overrides.update({get_current_user: authenticated, get_verified_user: authenticated})
        self.app.state.redis = None
        models = {
            id: {'id': id, 'name': id, 'owned_by': 'openai', 'info': {'meta': {}}} for id in ('base', 'other')
        }
        models['wilo'] = {**models['base'], 'id': 'wilo', 'preset': True, 'info': {'base_model_id': 'base', 'meta': {}}}
        self.app.state.MODELS = models
        specs = [{'name': name, 'description': name, 'parameters': {'type': 'object', 'properties': {}}} for name in Erp.tool_definitions]
        for target, name, value in (
            (main, 'get_all_models', AsyncMock()), (main, 'get_model_overlay', AsyncMock(return_value=models)),
            (main, 'check_model_access', AsyncMock()), (middleware, 'get_model_overlay', AsyncMock(return_value=models)),
            (middleware, '_get_accessible_mcp_connection', AsyncMock(return_value={'url': 'http://erp.test/mcp'})),
            (middleware, '_connect_mcp_server', AsyncMock(return_value=(self.erp, specs))),
            (chat, 'get_chat_models', AsyncMock(return_value=models)), (chat, 'check_model_access', AsyncMock()),
            (chat, 'generate_openai_chat_completion', self.model),
            (chats, 'get_available_wilo_model', AsyncMock(return_value=models['wilo'])),
            (model_access, 'get_all_models', AsyncMock()),
            (model_access, 'get_model_overlay', AsyncMock(return_value=models)),
            (model_access, 'check_model_access', AsyncMock()),
            (wilo_threads, 'send_native_push', self.push),
            (sio, 'emit', AsyncMock()), (wilo_threads, '_LOOK_SECONDS', 0.02),
        ):
            self.patches.enter_context(patch.object(target, name, value))
        self.patches.enter_context(patch('open_webui.events.EVENT_SINKS', []))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://webui.test')
        self.wilo = {id: _wilo_chat_id(id) for id in users}
        for id in users:
            assert (await self.request('POST', '/chats/wilo', id)).json() == {'id': self.wilo[id]}
        await self.switch('shadow', ['alice'])
        return self

    async def __aexit__(self, *_exc):
        await self.stop_followers()
        await self.client.aclose()
        self.patches.close()

    async def stop_followers(self):
        followers = tuple(self.following.values())
        for follower in followers:
            follower.cancel()
        await asyncio.gather(*followers, return_exceptions=True)

    async def request(self, method, path, user='alice', **kwargs):
        return await self.client.request(method, API + path, headers={'x-test-user': user}, **kwargs)

    async def switch(self, mode, testers=()):
        body = {'threads': mode, 'thread_testers': list(testers)}
        response = await self.request('POST', '/configs/wilo/targets', 'admin', json=body)
        assert response.status_code == 200 and body.items() <= response.json().items(), response.text

    async def model(self, request, form_data, user):
        from fastapi.responses import StreamingResponse

        chat_id = form_data['metadata']['chat_id']
        says = self.says[chat_id if chat_id in self.says else '']
        self.prompts[chat_id].append(json.loads(json.dumps({key: form_data[key] for key in ('messages', 'tools')})))
        said = says.pop(0)
        if isinstance(said, asyncio.Event):
            go, said = said, says.pop(0)
            await go.wait()
        if isinstance(said, Exception):
            raise said
        delta = {'content': said} if isinstance(said, str) else {'tool_calls': [
            {
                'index': index, 'id': f'call-{uuid4()}', 'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments)},
            }
            for index, (name, arguments) in enumerate(said if isinstance(said, list) else [said])
        ]}

        async def stream():
            for part, end in ((delta, None), ({}, 'stop' if isinstance(said, str) else 'tool_calls')):
                yield f'data: {json.dumps({"choices": [{"index": 0, "delta": part, "finish_reason": end}]})}\n\n'
            yield 'data: [DONE]\n\n'

        return StreamingResponse(stream(), media_type='text/event-stream')

    async def write(self, text, user='alice', chat=None, auth='jwt', model='wilo', parent=None):
        """Send a message as the browser does. Returns the reply once it is finished."""
        chat = chat or self.wilo[user]
        parent = parent or (await self.chats.get_chat_by_id(chat)).current_message_id
        question, answer = str(uuid4()), str(uuid4())
        response = await self.client.post('/api/chat/completions', headers={'x-test-user': user, 'x-test-auth': auth}, json={
            'model': model, 'stream': True, 'chat_id': chat, 'session_id': 'browser', 'id': answer, 'parent_id': parent,
            'user_message': {'id': question, 'parentId': parent, 'childrenIds': [answer], 'role': 'user', 'content': text,
                             'timestamp': int(time())},
            'tool_ids': ['server:mcp:erp'], 'features': {'voice': True, 'code_interpreter': True}, 'params': {},
        })
        if response.status_code != 200:
            return response
        return await self.until(lambda: self.chats.get_message_by_id_and_message_id(chat, answer), lambda reply: reply['done'])

    async def until(self, read, ready):
        async with asyncio.timeout(20):
            while not ready(value := await read()):
                await asyncio.sleep(0.02)
        return value

    async def hand_over(self, *says, sure=True, **job):
        """Alice asks for a job and Wilo hands it over. says is what the thread's model says. Returns the card's data."""
        self.says[self.wilo['alice']] = [call('work_in_thread', **job), 'Oke, aku kerjain di thread ya.']
        self.says[job.get('thread_id', '')] += says
        reply = await self.write('Tolong ya')
        [result] = [item for item in reply['output'] if item['type'] == 'function_call_output' and not item.get('hidden')
                    and 'started' in str(item['output'])]
        result = json.loads(result['output'][0]['text'])
        assert result['started'] is sure, result
        return result

    async def card(self, job, user='alice'):
        response = await self.request('GET', f'/chats/wilo/threads/{job["thread_id"]}?after={job["after"]}', user)
        return response.json() if response.status_code == 200 else response.status_code

    async def finished(self, job):
        return await self.until(lambda: self.card(job), lambda card: card['status'] != 'running')

    async def age(self, chat_id, seconds):
        from open_webui.models.chats import Chat

        async with self.db() as db:
            (await db.get(Chat, chat_id)).updated_at -= seconds
            await db.commit()

    async def messages(self, chat_id):
        """This chat, which has to be one line without branches."""
        from open_webui.utils.misc import get_message_list

        history = (await self.chats.get_chat_by_id(chat_id)).chat['history']
        assert len(history['messages']) == len(messages := get_message_list(history['messages'], history['currentId']))
        return messages

    async def said(self, chat_id):
        """Who wrote in this chat, in order."""
        return [message['role'] for message in await self.messages(chat_id)]

    async def came_back(self, *working):
        """What Wilo posted in Alice's chat without a model, once it follows no other jobs than these."""
        async def following():
            return set(self.following) - {(job['thread_id'], job['after']) for job in working}

        await self.until(following, lambda jobs: not jobs)
        return [message['content'] for message in await self.messages(self.wilo['alice'])
                if message['role'] == 'assistant' and message['content'] and not message.get('output')]

    async def threads(self):
        """What Wilo's own chat was told about the threads the last time someone wrote there."""
        lists = [message['content'] for message in self.prompts[self.wilo['alice']][-1]['messages'] if '<threads>' in str(message.get('content'))]
        assert len(lists) <= 2, 'The one from before may still be there, older ones may not'
        return lists[-1].splitlines()[1:-1] if lists else []


def names(prompt):
    return {tool['function']['name'] for tool in prompt['tools']}


def link(job):
    return f'[{job["title"]}](/c/{job["thread_id"]})'


def result(job, text):
    return f'{text}\n\nDetailnya: {link(job)}'


async def _check_job():
    async with Office() as w:
        # The model tries a change first, which a thread has no tool for.
        job = await w.hand_over(call('erp_task_close'), call('erp_query_dataset'), REPORT, task=JOB, title=TITLE)
        thread = job['thread_id']
        assert job == {'started': True, 'thread_id': thread, 'after': '', 'title': TITLE}
        assert await w.finished(job) == {'title': TITLE, 'status': 'done'}
        assert w.erp.calls == ['query_dataset']

        # Wilo comes back with the result, without the details and without asking a model again.
        assert await w.came_back() == [result(job, ANSWER)]
        assert await w.said(w.wilo['alice']) == ['user', 'assistant', 'assistant']
        assert len(w.prompts[w.wilo['alice']]) == 2
        [first, *_], [offered, *_] = w.prompts[thread], w.prompts[w.wilo['alice']]
        assert {'work_in_thread', 'erp_task_close', 'erp_send_chat', 'ask_user'} <= names(offered)
        assert 'erp_query_dataset' in names(first) and not names(first) & {
            'work_in_thread', 'erp_task_close', 'erp_send_chat', 'ask_user', 'execute_code', 'send_message', 'delegate_task',
        }
        system, message = first['messages'][0]['content'], first['messages'][-1]['content']
        assert 'This chat is a thread' in system and JOB in message and 'Tolong ya' not in json.dumps(first)
        assert 'This chat is a thread' not in json.dumps(offered)

        # It is as private as Wilo's chat, runs as Wilo, and stays out of the list of chats.
        chat = await w.chats.get_chat_by_id(thread)
        assert chat.meta['wilo_private'] is True and chat.meta['parent_chat_id'] == w.wilo['alice']
        assert {m['model'] for m in chat.chat['history']['messages'].values()} == {'wilo'}
        assert (await w.request('GET', f'/chats/{thread}')).json()['wilo_model']['id'] == 'wilo'
        for user in ('bob', 'admin'):
            assert (await w.request('GET', f'/chats/{thread}', user)).status_code == 404 == await w.card(job, user)
        assert thread not in (await w.request('GET', '/chats/')).text
        [listed] = (await w.request('GET', f'/chats/{w.wilo["alice"]}/children')).json()
        assert (listed['id'], listed['title'], listed['status']) == (thread, TITLE, 'done')

        # Whoever writes in it talks to Wilo too, which still only reads.
        w.says[thread] = ['Yang paling lama INV-1.']
        assert (await w.write('Yang paling lama yang mana?', chat=thread, model='other'))['model'] == 'wilo'
        last = w.prompts[thread][-1]
        assert 'erp_task_close' not in names(last) and 'This chat is a thread' in last['messages'][0]['content']
        assert await w.came_back() == [result(job, ANSWER)]  # They read that answer in the thread itself.

        # Wilo's chat knows the result, and reads the thread when they ask for more.
        w.says[w.wilo['alice']] = [call('view_chat', chat_id=thread), 'INV-2.']
        await w.write('Yang paling besar yang mana?')
        before, after = (json.dumps(prompt, ensure_ascii=False) for prompt in w.prompts[w.wilo['alice']][-2:])
        assert ANSWER in before and 'INV-2' not in before and 'INV-2' in after


async def _check_follow_up():
    async with Office() as w:
        first = await w.hand_over(REPORT, task=JOB, title=TITLE)
        await w.finished(first)
        other = await w.hand_over('Ada 3 kontainer.', task='Hitung kontainer minggu ini', title='Kontainer minggu ini')
        await w.finished(other)
        assert first['thread_id'] != other['thread_id']

        # Finished threads can be continued, and the last used one is on top.
        thread = first['thread_id']
        await w.age(thread, 100)
        more = await w.hand_over('Dengan Desember jadi Rp 12 juta.', task='Tambahkan Desember', thread_id=thread)
        lines = await w.threads()
        assert [line.split(' | ')[:3] for line in lines] == [
            [other['thread_id'], 'Kontainer minggu ini', 'finished'], [thread, TITLE, 'finished'],
        ]
        assert more['thread_id'] == thread and more['title'] == TITLE and more['after']
        assert (await w.finished(more))['status'] == (await w.card(first))['status'] == 'done'
        assert await w.came_back() == [
            result(first, ANSWER), result(other, 'Ada 3 kontainer.'), result(more, 'Dengan Desember jadi Rp 12 juta.'),
        ]
        assert REPORT in json.dumps(w.prompts[thread][-1], ensure_ascii=False).replace('\\n', '\n')
        assert await w.said(thread) == ['user', 'assistant'] * 2

        # A new name shows up everywhere. An archived thread is closed, and so is everything that is not theirs.
        await w.chats.update_chat_title_by_id(thread, 'Piutang Maju')
        assert (await w.card(first))['title'] == 'Piutang Maju'
        assert (await w.request('POST', f'/chats/{other["thread_id"]}/archive')).status_code == 200
        ordinary = str(uuid4())
        from open_webui.models.chats import ChatForm

        await w.chats.insert_new_chat(ordinary, 'alice', ChatForm(chat={'title': 'Biasa'}))
        for id in (other['thread_id'], ordinary, w.wilo['alice'], w.wilo['bob'], 'x'):
            refused = await w.hand_over(task='Lanjut', thread_id=id, sure=False)
            assert 'no thread with this ID' in refused['error'], id
        assert [line.split(' | ')[1] for line in await w.threads()] == ['Piutang Maju']
        assert (await w.chats.get_chat_by_id(ordinary)).chat['history']['messages'] == {}

        # Deleting Wilo's chat takes its threads along.
        assert (await w.request('DELETE', f'/chats/{w.wilo["alice"]}')).status_code == 200
        assert await w.card(first) == 404 and await w.chats.get_chat_by_id(thread) is None


async def _check_busy():
    async with Office() as w:
        go = asyncio.Event()
        jobs = []
        for number in range(3):
            jobs.append(await w.hand_over(go, f'Beres {number}.', task=f'Kerjaan {number}', title=f'Kerjaan {number}'))
            assert (await w.card(jobs[-1]))['status'] == 'running'
        assert 'still working' in (await w.hand_over(task='Satu lagi', sure=False))['error']
        # More about a job that still runs is allowed. It is read when the thread gets there.
        w.says[jobs[0]['thread_id']] = []
        extra = await w.hand_over(task='Tambahkan juga ongkirnya', thread_id=jobs[0]['thread_id'])
        assert (await w.card(extra))['status'] == 'running'
        assert await w.hand_over(task='Dan diskonnya', thread_id=jobs[0]['thread_id']) == extra
        w.says[jobs[0]['thread_id']] = ['Ongkirnya Rp 1 juta, tanpa diskon.']
        assert await w.came_back(*jobs, extra) == []
        go.set()
        # The thread read the last two together, so Wilo has one reply for both.
        assert sorted(await w.came_back()) == sorted([
            *(result(job, f'Beres {number}.') for number, job in enumerate(jobs)),
            result(extra, 'Ongkirnya Rp 1 juta, tanpa diskon.'),
        ])
        last = json.dumps(w.prompts[jobs[0]['thread_id']][-1])
        assert 'ongkirnya' in last and 'diskonnya' in last
        assert (await w.finished(await w.hand_over('Beres.', task='Satu lagi')))['title'] == 'Satu lagi'


async def _check_own_chat_busy():
    async with Office() as w:
        thread_go, chat_go, wilo = asyncio.Event(), asyncio.Event(), w.wilo['alice']
        job = await w.hand_over(thread_go, REPORT, task=JOB, title=TITLE)
        # Wilo answers something else while the thread finishes. The result waits for that answer.
        w.says[wilo] = [chat_go, 'Buka jam 8.']
        other = asyncio.create_task(w.write('Gudang buka jam berapa?'))
        await w.until(lambda: w.messages(wilo), lambda messages: len(messages) == 4)
        thread_go.set()
        assert (await w.finished(job))['status'] == 'done'
        await asyncio.sleep(0.2)
        assert await w.came_back(job) == []
        chat_go.set()
        answer = await other
        assert await w.came_back() == [result(job, ANSWER)]
        assert (await w.messages(wilo))[-1]['parentId'] == answer['id']

        # They sent this before their browser showed the result. It goes below the result, and Wilo reads both.
        w.says[wilo] = ['Sama-sama.']
        await w.write('Makasih', parent=answer['id'])
        assert await w.said(wilo) == ['user', 'assistant', 'user', 'assistant', 'assistant', 'user', 'assistant']
        assert ANSWER in json.dumps(w.prompts[wilo][-1], ensure_ascii=False)

        # Editing an earlier question still starts a branch there.
        w.says[wilo] = ['Jam 9.']
        asked = (await w.messages(wilo))[2]
        edited = await w.write('Kantor buka jam berapa?', parent=asked['parentId'])
        question = await w.chats.get_message_by_id_and_message_id(wilo, edited['parentId'])
        assert question['parentId'] == asked['parentId']


async def _check_open_card():
    async with Office() as w:
        thread_go, wilo = asyncio.Event(), w.wilo['alice']
        job = await w.hand_over(thread_go, REPORT, task=JOB, title=TITLE)
        # Wilo's chat shows a card for a change in V3 and waits for their choice. The result waits too.
        w.says[wilo] = [call('erp_task_close')]
        other = asyncio.create_task(w.write('Tutup task 81'))

        async def idle():
            from open_webui.runs import has_active_runs

            return len(await w.messages(wilo)) == 4 and not await has_active_runs(None, wilo)

        await w.until(idle, bool)
        thread_go.set()
        assert (await w.finished(job))['status'] == 'done'
        await asyncio.sleep(0.2)
        assert await w.came_back(job) == []
        assert (await w.request('POST', f'/chats/{wilo}/runs/cancel')).status_code == 200
        await other
        assert await w.came_back() == [result(job, ANSWER)]


async def _check_failures():
    from open_webui.utils import wilo_threads

    async with Office() as w:
        job = await w.hand_over(RuntimeError('provider down'), task=JOB)
        assert job['title'] == JOB[:60]
        assert await w.finished(job) == {'title': JOB[:60], 'status': 'failed'}
        [failed] = await w.came_back()
        assert failed == f'Maaf, {link(job)} gagal di tengah jalan. Kalau mau aku coba lagi, bilang aja.'
        # The server stopped halfway: no run is left, and the reply never finished.
        chat = await w.chats.get_chat_by_id(job['thread_id'])
        await w.chats.upsert_message_to_chat_by_id_and_message_id(chat.id, chat.current_message_id, {'done': False, 'error': None})
        assert (await w.card(job))['status'] == 'running'
        with patch.object(wilo_threads, 'time', lambda: time() + 61):
            assert (await w.card(job))['status'] == 'stopped'
        # Someone stopped it while the model was working on it.
        job = await w.hand_over(asyncio.Event(), REPORT, task=JOB, title=TITLE)

        async def asked():
            return w.prompts[job['thread_id']]

        await w.until(asked, bool)
        assert (await w.request('POST', f'/chats/{job["thread_id"]}/runs/cancel')).status_code == 200
        assert await w.finished(job) == {'title': TITLE, 'status': 'stopped'}
        assert await w.came_back() == [failed]  # They know that they stopped it.
        # A lookup that needs their approval. Wilo says so once, and then waits.
        with patch.object(w.erp, 'approval_required_tools', {'query_dataset'}):
            job = await w.hand_over(call('erp_query_dataset'), REPORT, task=JOB, title=TITLE)
            assert (await w.finished(job))['status'] == 'waiting'
        await w.until(lambda: w.messages(w.wilo['alice']), lambda messages: 'persetujuan' in messages[-1]['content'])
        await asyncio.sleep(0.2)
        assert await w.came_back(job) == [failed, f'{link(job)} butuh persetujuan kamu dulu.']
        # Deleting the thread ends it.
        assert (await w.request('DELETE', f'/chats/{job["thread_id"]}')).status_code == 200
        assert len(await w.came_back()) == 2
        # Nothing stays behind when a job could not start.
        before = await wilo_threads._threads('alice')
        for task in (' ', JOB):
            with patch.object(w.chats, 'require_chat_creation_permission', AsyncMock()), patch(
                'open_webui.utils.subagents.process_pending_internal_messages', AsyncMock(side_effect=RuntimeError)
            ):
                await w.hand_over(task=task, sure=False)
        assert await wilo_threads._threads('alice') == before


async def _check_switch():
    async with Office() as w:
        async def offered(user, **how):
            w.says[w.wilo[user]] = ['Halo.']
            await w.write('Halo', user, **how)
            return 'work_in_thread' in names(w.prompts[w.wilo[user]][-1])

        assert await offered('alice') and not await offered('bob')
        assert not await offered('alice', auth='api_key')  # Only someone's own message starts a job.
        await w.switch('on')
        assert await offered('bob')
        await w.switch('off', ['alice'])
        assert not await offered('alice')
        body = {'threads': 'on'}
        assert (await w.request('POST', '/configs/wilo/targets', json=body)).status_code in (401, 403)
        assert (await w.request('POST', '/configs/wilo/targets', 'admin', json={'threads': 'maybe'})).status_code == 422

        # Other chats still can't use Wilo's preset, and a thread that exists goes on without the switch.
        ordinary = str(uuid4())
        from open_webui.models.chats import ChatForm

        await w.chats.insert_new_chat(ordinary, 'alice', ChatForm(chat={'title': 'Biasa'}))
        assert (await w.write('Halo', chat=ordinary)).status_code == 404
        await w.switch('on')
        job = await w.hand_over(REPORT, task=JOB)
        await w.finished(job)
        await w.switch('off')
        w.says[job['thread_id']] = ['Bisa.']
        assert (await w.write('Masih bisa?', chat=job['thread_id']))['model'] == 'wilo'


def _check_result():
    from open_webui.utils.wilo_threads import _REPLY_CHARS, _answer, _reply, _short

    def said(text, **more):
        return {'type': 'message', 'content': [{'type': 'output_text', 'text': text}], **more}

    looked = [{'type': 'function_call', 'call_id': '1'}, {'type': 'function_call_output', 'call_id': '1'}]
    top = f'{ANSWER} Yang terbesar:\n\n- INV-2: 6 juta\n- INV-1: 4 juta\n\nMau aku urutkan?'
    for output, result in (
        ([said('Aku cek dulu.'), *looked, said(f'{top}\n\n## Rincian\n\nSumbernya V3.')], top),
        # Details can start right below the last sentence.
        *(([said(f'{top}\n{below}\nLagi')], top) for below in ('### Rincian', '| A |\n|---|', '```\nkode\n```', '---')),
        ([said(f'# Rekap\n\n| A |\n|---|\n\n{ANSWER}')], ANSWER),
        ([said('# Cuma judul')], ''),
        # Stopped between two lookups, or halfway the answer.
        ([said('Aku cek dulu.'), *looked], ''),
        ([*looked, said('PT Maju masih pu', status='incomplete')], ''),
        ([], 'Lama'),
    ):
        assert _short(_answer({'output': output, 'content': 'Lama'})) == result, output
    assert _reply('1', {'title': 'Rekap *A* [B]', 'status': 'done', 'result': ''}) == '[Rekap \\*A\\* (B)](/c/1) udah selesai.'
    long = _short('kata ' * 400)
    assert long.endswith('kata…') and len(long) <= _REPLY_CHARS + 1


async def _check():
    from open_webui.internal.db import async_engine

    _check_result()
    for check in (
        _check_job, _check_follow_up, _check_busy, _check_own_chat_busy, _check_open_card, _check_failures, _check_switch,
    ):
        await check()
        print(check.__name__, 'ok', flush=True)
    await async_engine.dispose()


@contextmanager
def disposable_database():
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-threads-') as directory:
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
        yield


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with disposable_database():
        asyncio.run(_check())
