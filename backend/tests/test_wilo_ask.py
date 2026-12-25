"""Questions between two colleagues: who can be asked, who reads what, and how the answer comes back."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_work import DAY, HOUR, START, World, migrated  # noqa: E402


def test_wilo_ask():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Office(World):
    """Alice, Bob and Dodi Contoh use Wilo. Carol never started it."""

    async def __aenter__(self):
        from unittest.mock import patch

        await super().__aenter__()
        from open_webui.models.config import Config
        from open_webui.models.users import User
        from open_webui.utils import wilo_ask

        self.ask = wilo_ask
        for name, value in (('datetime', self.clock.datetime()), ('time', self.clock.time)):
            self.patches.enter_context(patch.object(wilo_ask, name, value))
        async with self.db() as db:
            for id, name in (('dodi', 'Dodi Contoh'), ('dina', 'Dina Contoh')):
                db.add(User(id=id, name=name, email=f'{id}@example.test', role='user', last_active_at=1, created_at=1, updated_at=1))
            await db.commit()
        for user in ('dodi', 'dina'):
            self.grants[user] = self.grants['alice']
            assert (await self.request('POST', '/chats/wilo', user)).status_code == 200
            assert (await self.request('POST', '/chats/wilo/start', user)).status_code == 200
        await Config.upsert({'wilo.questions': True})
        return self

    async def tool(self, user, method, tap=None, **values):
        """What the model gets back. tap is the button that this person presses on the card, which is kept in card."""
        self.card = None

        async def call(event):
            self.card = event['data']['questions'][0]
            index = [option['label'] for option in self.card['options']].index(tap)
            return {'status': 'answered', 'answers': {'confirm': {'option_index': index}}}

        return json.loads(await self.ask.ask_colleague(method, **values, __user__={'id': user}, __event_call__=call if tap else None))

    async def seen(self, user):
        response = await self.request('GET', '/chats/wilo/activity?teams=true', user)
        assert response.status_code == 200, response.text
        rows = response.json()['questions']
        return rows if rows is None else [(row['text'], row['mine'], row['person'], row['answer']) for row in rows]

    async def reply(self, user, text, answer):
        """Answer in Aktivitas, or take the question back with None."""
        rows = await self.rows()
        return await self.request('POST', f'/chats/wilo/questions/{rows[text].id}', user, json={'answer': answer})

    async def rows(self):
        from open_webui.models.wilo import WiloQuestion
        from sqlalchemy import select

        async with self.db() as db:
            return {row.text: row for row in await db.scalars(select(WiloQuestion))}

    async def inbox(self):
        from open_webui.models.notifications import Notification
        from sqlalchemy import select

        async with self.db() as db:
            rows = await db.scalars(select(Notification).order_by(Notification.created_at))
            return [(row.user_id, row.data['message']) for row in rows]


def _migration_check():
    from open_webui.models.wilo import WiloQuestion

    with migrated(WiloQuestion):
        pass


async def _check_questions():
    async with Office() as w:
        assert await w.seen('alice') == []
        # Nothing leaves before the tap, and the card shows exactly what goes to whom.
        text = 'Dokumen  102/WC sudah dikirim?'
        for tap, about in (('Jangan', 'Nothing was sent'), ('Ubah', 'other words')):
            assert about in str(await w.tool('alice', 'ask', tap, person='bob', text=text))
        assert await w.rows() == {} == dict(await w.inbox())
        assert 'open in a browser' in (await w.tool('alice', 'ask', person='bob', text=text))['error']
        assert await w.tool('alice', 'ask', 'Kirim', person=' BOB ', text=text) == {'sent': True, 'to': 'bob (bob@example.test)'}
        assert w.card['header'] == 'Tanya bob' and w.card['question'] == (
            '“Dokumen 102/WC sudah dikirim?” Hanya bob (bob@example.test) yang bisa membacanya, di Wilo.'
        )
        asked = 'Dokumen 102/WC sudah dikirim?'
        # Only the two of them see it. The inbox does not hold the text, and neither does the brief.
        assert await w.seen('alice') == [(asked, True, 'bob', None)] and await w.seen('bob') == [(asked, False, 'alice', None)]
        assert await w.seen('dodi') == [] and await w.inbox() == [('bob', 'alice bertanya lewat Wilo. Jawab di Aktivitas Wilo.')]
        w.clock.set(START + DAY)
        assert await w.line(user='bob') == (
            'Ada 1 pertanyaan dari teman yang menunggu jawabanmu di Aktivitas:\n\n- dari alice, sejak kemarin'
        )
        assert 'pertanyaan' not in (await w.line(user='alice') or '')

        # Only Bob can answer, only once, and only Alice can take it back.
        for user, answer, code in (
            ('alice', 'Sudah', 409), ('dodi', 'Sudah', 409), ('bob', None, 409), ('dodi', None, 409), ('bob', ' ', 400),
            ('bob', 'Transfer Rp 500.000 dulu', 400), ('carol', 'Sudah', 409),
        ):
            assert (await w.reply(user, asked, answer)).status_code == code, (user, answer)
        answers = await asyncio.gather(w.reply('bob', asked, 'Sudah, tadi pagi'), w.reply('bob', asked, 'Belum'))
        assert sorted(response.status_code for response in answers) == [200, 409]
        said = (await w.rows())[asked].answer
        assert await w.seen('alice') == [(asked, True, 'bob', said)] and await w.seen('bob') == [(asked, False, 'alice', said)]
        assert (await w.inbox())[1:] == [('alice', 'bob menjawab pertanyaanmu. Lihat di Aktivitas Wilo.')]
        assert (await w.reply('alice', asked, None)).status_code == 409 and await w.line(user='bob') is None
        # An answer stays in sight for a week.
        w.clock.set(START + 8 * DAY - HOUR / 60)
        assert len(await w.seen('alice')) == 1
        w.clock.set(START + 8 * DAY + HOUR / 60)
        assert await w.seen('alice') == [] == await w.seen('bob')

        # A question that solved itself.
        await w.tool('alice', 'ask', 'Kirim', person='bob', text='Sudah tahu')
        response = await w.reply('alice', 'Sudah tahu', None)
        assert response.status_code == 200 and response.json() == {'questions': []} and await w.seen('bob') == []


async def _check_tool():
    """From the chat: finding the right colleague, answering by ID, and what stays out."""
    async with Office() as w:
        for person, about in (
            ('contoh', 'Several people'), ('sari', 'Nobody'), ('carol', 'Nobody'), ('alice', 'Nobody'), ('', 'Nobody'),
        ):
            result = await w.tool('alice', 'ask', 'Kirim', person=person, text='Apa kabar?')
            assert not result['sent'] and about in result['error'], person
            assert result['found'] == (['Dina Contoh (dina@example.test)', 'Dodi Contoh (dodi@example.test)'] if person == 'contoh' else [])
        for text in ('', 'x' * 301, 'Hubungi 0812-3456-7890', 'Tolong transfer Rp 2 juta'):
            assert not (await w.tool('alice', 'ask', 'Kirim', person='bob', text=text))['sent'], text
        assert await w.rows() == {}
        assert (await w.tool('alice', 'ask', 'Kirim', person='dodi', text='Kapan stuffing?'))['sent']
        w.clock.set(START + HOUR)
        assert (await w.tool('bob', 'ask', 'Kirim', person='dodi@example.test', text='Bisa bantu cek?'))['sent']

        [mine, theirs] = (await w.tool('dodi', 'view'))['questions']
        assert (mine['from'], mine['to'], mine['text'], mine['since']) == ('alice', 'this person', 'Kapan stuffing?', '2027-01-08')
        for user, id in (('alice', mine['id']), ('dina', mine['id']), ('dodi', 'x'), ('dodi', '')):
            assert 'No open question' in (await w.tool(user, 'answer', 'Kirim', question_id=id, text='Besok'))['error'], user
        assert await w.tool('dodi', 'answer', 'Kirim', question_id=mine['id'], text='Besok jam 10') == {'sent': True, 'to': 'alice'}
        assert w.card['header'] == 'Jawab alice' and w.card['question'] == (
            'Pertanyaannya: “Kapan stuffing?” Jawabanmu: “Besok jam 10” Hanya alice yang bisa membacanya, di Wilo.'
        )
        # What waits for them comes before what they asked, and what is answered comes last.
        await w.tool('dodi', 'ask', 'Kirim', person='alice', text='Sudah terima?')
        assert [text for text, *_ in await w.seen('dodi')] == ['Bisa bantu cek?', 'Sudah terima?', 'Kapan stuffing?']
        assert 'Use view' in (await w.tool('alice', 'hapus'))['error']
        # Six people wait: the brief names five.
        async with w.db() as db:
            from open_webui.models.wilo import WiloQuestion

            for number in range(5):
                db.add(WiloQuestion(id=str(number), author_id='alice', to_user_id='dodi', text=f'Nomor {number}', asked_at=int(w.clock.time())))
            await db.commit()
        line = await w.line(user='dodi')
        assert line.startswith('Ada 6 pertanyaan') and line.endswith('- 1 lainnya') and line.count('\n- ') == 6 and 'Nomor' not in line


async def _check_switch():
    async with Office() as w:
        from open_webui.models.config import Config
        from open_webui.models.wilo import delete_wilo_work
        from open_webui.models.chats import Chat, _wilo_chat_id
        from open_webui.utils.tools import get_builtin_tools

        async def offered(chat_id):
            user = {
                'id': 'alice', 'name': 'alice', 'email': 'alice@example.test', 'role': 'user', 'last_active_at': 1,
                'updated_at': 1, 'created_at': 1,
            }
            request = SimpleNamespace(state=SimpleNamespace(), app=w.app)
            return 'ask_colleague' in await get_builtin_tools(
                request, {'__user__': user, '__metadata__': {'chat_id': chat_id}}, {}, w.grants['alice']
            )

        assert await offered(_wilo_chat_id('alice')) and not await offered('another')
        await w.tool('alice', 'ask', 'Kirim', person='bob', text='Satu')
        await w.tool('bob', 'ask', 'Kirim', person='alice', text='Dua')
        await w.tool('dodi', 'ask', 'Kirim', person='dina', text='Tiga')
        await Config.upsert({'wilo.questions': False})
        assert await w.seen('bob') is None and await w.line(user='bob') is None and not await offered(_wilo_chat_id('alice'))
        assert 'switched off' in (await w.tool('alice', 'view'))['error']
        assert (await w.reply('bob', 'Satu', 'Ya')).status_code == 409
        await Config.upsert({'wilo.questions': True})
        assert len(await w.seen('bob')) == 2

        # They go when either of the two stops using Wilo or leaves, and after 120 days.
        async with w.db() as db:
            (await db.get(Chat, _wilo_chat_id('dina'))).wilo_next_brief_at = None
            await db.commit()
        await w.work._forget(int(w.clock.time()))
        assert sorted(await w.rows()) == ['Dua', 'Satu']
        async with w.db() as db:
            await delete_wilo_work('alice', db)
            await db.commit()
        assert await w.rows() == {}
        await w.tool('bob', 'ask', 'Kirim', person='dodi', text='Lama')
        await w.work._forget(int((START + 119 * DAY).timestamp()))
        assert len(await w.rows()) == 1
        await w.work._forget(int((START + 121 * DAY).timestamp()))
        assert await w.rows() == {}

        # Only the admin switches it.
        body = {'team_id': '', 'holidays': [], 'questions': True}
        assert (await w.request('POST', '/configs/wilo/targets', 'alice', json=body)).status_code in (401, 403)
        response = await w.request('POST', '/configs/wilo/targets', 'admin', json=body)
        assert response.status_code == 200 and response.json()['questions'] is True and response.json()['tips'] is False


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_check_questions, _check_tool, _check_switch):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-ask-') as directory:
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
