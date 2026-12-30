"""What cannot wait for the brief: when Wilo posts it, and which browsers it wakes up."""

import asyncio
import base64
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_sources import MONDAY, Shop, row  # noqa: E402
from test_wilo_work import DAY, HOUR, NEXT, NS, START, migrated  # noqa: E402

FCM, APPLE = 'https://fcm.googleapis.com/fcm/send/a:b', 'https://web.push.apple.com/QOx'
BOB, SECOND = 'https://jmt17.google.com/fcm/send/c:d', HOUR / 3600


def test_wilo_urgent():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Watch(Shop):
    """Late containers and overdue invoices are on. Only the first is urgent. The push services are fake."""

    async def __aenter__(self):
        import aiohttp

        await super().__aenter__()
        from open_webui.models.chats import _wilo_chat_id
        from open_webui.utils import wilo, wilo_urgent

        self.urgent, self.chat_of, self.pushes, self.answers = wilo_urgent, _wilo_chat_id, [], {}

        async def post(url, *, headers, allow_redirects, timeout):
            assert allow_redirects is False and timeout.total == 10
            self.pushes.append((url, headers))
            if (status := self.answers.get(url, 201)) is None:
                raise aiohttp.ClientConnectionError('down')
            return SimpleNamespace(status=status, closed=False, close=lambda: None)

        for name, value in (
            ('datetime', self.clock.datetime()), ('time', self.clock.time), ('_owner_model', wilo._owner_model),
            ('get_session', AsyncMock(return_value=SimpleNamespace(post=post))),
        ):
            self.patches.enter_context(patch.object(wilo_urgent, name, value))
        await self.switch(container_delayed='on', invoice_overdue='on')
        return self

    async def messages(self, user='alice'):
        from open_webui.models.chat_messages import ChatMessages

        rows = await ChatMessages.get_messages_map_by_chat_id(self.chat_of(user))
        return {id: message['content'] for id, message in rows.items()}

    async def post(self, at=None, user='alice'):
        """Let the scheduler look now. Returns what it added to the chat."""
        if at:
            self.clock.set(at)
        before = await self.messages(user)
        await self.urgent.post_urgent(self.app)
        return [text for id, text in (await self.messages(user)).items() if id not in before]

    async def late(self, *numbers, at=None, employee='101'):
        """V3 lists these containers from this moment."""
        self.erp.give(employee, 'container_delayed', *(row(number, label=f'TEMU{number}', state='Delay', count=1) for number in numbers))
        await self.check(at)

    async def edit(self, user='alice', **values):
        from open_webui.models.chats import Chat

        async with self.db() as db:
            chat = await db.get(Chat, self.chat_of(user))
            for key, value in values.items():
                setattr(chat, key, value)
            await db.commit()
            return chat.meta

    async def says(self, role, user='alice', **about):
        """Add a message to the end of the chat."""
        from open_webui.models.chats import Chats

        async with Chats._chat_transaction(self.chat_of(user)) as (db, chat):
            leaf = await Chats.wilo_leaf(db, chat)
            id = await Chats.append_wilo_message(db, chat, leaf, 'Halo', int(self.clock.time()))
        from open_webui.models.chat_messages import ChatMessage

        async with self.db() as db:
            message = await db.get(ChatMessage, f'{self.chat_of(user)}-{id}')
            message.role = role
            for key, value in about.items():
                setattr(message, key, value)
            await db.commit()

    async def inbox(self):
        from open_webui.models.notifications import Notification
        from sqlalchemy import select

        async with self.db() as db:
            return list(await db.scalars(select(Notification)))

    async def device(self, endpoint, on=True, user='alice'):
        return await self.request('POST', '/chats/wilo/devices', user, json={'endpoint': endpoint, 'on': on})

    async def push(self, user='alice'):
        return (await self.request('GET', '/chats/wilo/activity?teams=true', user)).json()['push']


def _migration_check():
    from open_webui.models.wilo import WiloDevice

    with migrated(WiloDevice):
        pass


async def _check_posts():
    """Once per item, in working hours, and never in the middle of something."""
    async with Watch() as w:
        w.erp.give('101', 'invoice_overdue', row(1))
        await w.late(30, 31, 32)
        [text] = await w.post()
        assert text == (
            'Ini baru masuk dan perlu kamu lihat sekarang:\n\n'
            '- Kontainer terlambat (3): [TEMU30](https://work.wilopocargo.com/container/30) Delay, 1 customer kamu; '
            '[TEMU31](https://work.wilopocargo.com/container/31) Delay, 1 customer kamu; 1 lainnya. '
            'Customernya sudah dapat broadcast dari V3.'
        ), text
        assert len((await w.edit() or {}).get('wilo_activity', {}).get('spoke_at', ())) == 1  # Counts with what Wilo says about email.
        # The brief mentions only what Wilo did not post. Bob has nothing.
        assert await w.post() == [] and len(await w.messages('bob')) == 1 and len(await w.messages()) == 2
        brief = await w.brief()
        assert 'Invoice lewat jatuh tempo (1)' in brief and 'Kontainer' not in brief

        # At most one message in three hours, with everything that came in meanwhile.
        for number, at in ((33, START + NEXT), (34, START + 5 * NEXT)):
            await w.late(*range(30, number + 1), at=at)
            assert await w.post() == [], number
        assert await w.post(START + 3 * HOUR - SECOND) == []
        [text] = await w.post(START + 3 * HOUR)
        assert '(2): [TEMU33]' in text and '[TEMU34]' in text
        # What is left at the end of the day comes with the next brief. After a day it is no news any more.
        await w.late(*range(30, 36), at=START.replace(hour=14, minute=40))
        assert await w.post(START.replace(hour=14, minute=59)) == [] and 'TEMU35' in await w.brief(posts=False)
        await w.check(MONDAY.replace(hour=8))
        assert await w.post() == [] and 'TEMU35' in await w.brief()

    async with Watch() as w:
        # It also reaches the inbox, for whoever works in another chat. Nobody else hears of it.
        await w.late(30)
        await w.post()
        [mention] = await w.inbox()
        [message_id] = [id for id, text in (await w.messages()).items() if 'TEMU30' in text]
        assert (mention.user_id, mention.event_type, mention.resource_id, mention.object_id) == (
            'alice', 'chat.mentioned', w.chat_of('alice'), f'{w.chat_of("alice")}-{message_id}',
        )

    async with Watch() as w:
        # Not at night and not early.
        await w.late(30, at=START.replace(hour=17))
        assert await w.post() == []
        saturday = START.replace(day=9)
        await w.check(saturday.replace(hour=7, minute=30))
        assert await w.post(saturday.replace(hour=7, minute=59)) == [] and len(await w.post(saturday.replace(hour=8))) == 1
        # Someone whose turn comes after 17.00, because the others took long, hears it from the brief.
        await w.late(30, 31, at=saturday.replace(hour=16, minute=45))
        real = w.urgent._owner_model

        async def slow(request, user_id):
            w.clock.set(saturday.replace(hour=17))
            return await real(request, user_id)

        with patch.object(w.urgent, '_owner_model', slow):
            assert await w.post(saturday.replace(hour=16, minute=59)) == []
        assert len(await w.post(saturday.replace(hour=16, minute=59))) == 1

        # Not on Sunday, even if something had checked V3, and not on a day off either.
        from open_webui.models.config import Config
        from open_webui.models.wilo import WiloItem
        from sqlalchemy import update

        await w.late(30, 31, 32, at=saturday.replace(hour=17, minute=30))
        async with w.db() as db:
            await db.execute(update(WiloItem).values(last_seen_at=int((saturday + DAY).timestamp())))
            await db.commit()
        assert await w.post(saturday + DAY) == []
        await Config.upsert({'wilo.holidays': ['2027-01-11']})
        await w.late(*range(30, 34), at=MONDAY.replace(hour=7, minute=30))
        assert await w.post(MONDAY.replace(hour=8)) == []
        await Config.upsert({'wilo.holidays': ['2027-01-12']})
        assert len(await w.post(MONDAY.replace(hour=8, minute=1))) == 1

    async with Watch() as w:
        # Nobody could check V3 for over an hour, so what it said may be over.
        await w.late(30)
        assert await w.post(START + HOUR) == []
        await w.check(START + HOUR)
        assert len(await w.post()) == 1

    async with Watch() as w:
        # Not while they wait for an answer, or while Wilo works on something in this chat.
        await w.late(30)
        await w.says('user')
        with patch.object(w.urgent, '_owner_model', AsyncMock(return_value=(None, None))) as asked:
            assert await w.post() == [] and not asked.called
        with patch.object(w.urgent, 'idle_wilo_leaf', AsyncMock(side_effect=[None, False])):
            assert await w.post() == []  # They wrote while Wilo was looking.
        await w.says('assistant')
        with patch('open_webui.utils.wilo.wilo_call_active', return_value=True):
            assert await w.post() == []
        with patch.object(w.urgent, 'has_active_runs', AsyncMock(return_value=True)):
            assert await w.post() == []
        # Not while Wilo is paused, also when they paused it just now. Nor while it writes the brief.
        assert await w.urgent._waiting(int(w.clock.time())) == ['alice']
        await w.edit(wilo_next_brief_at=-1)
        assert await w.urgent._waiting(int(w.clock.time())) == []
        with patch.object(w.urgent, '_waiting', AsyncMock(return_value=['alice'])):
            assert await w.post() == []
        await w.edit(wilo_next_brief_at=w.clock.time_ns() + 24 * 3600 * NS)
        from open_webui.models.chats import Chat

        async with w.db() as db:
            meta = (await db.get(Chat, w.chat_of('alice'))).meta
        await w.edit(meta={**meta, 'wilo_claim_id': 'x'})
        assert await w.post() == []
        await w.edit(meta=meta)
        # Not when they may no longer use Wilo, or are signed out of ERP.
        grant = w.grants.pop('alice')
        assert await w.post() == []
        w.grants['alice'] = grant
        await w.sign_in()
        assert await w.post() == []
        await w.sign_in(token={'access_token': 'fixture'})
        assert await w.post() == []  # That can be someone else in V3. The next check tells.
        await w.check(START + NEXT)
        # A message that fails leaves the item untold, and one person's trouble does not stop another's message.
        await w.late(40, at=START + 2 * NEXT, employee='102')
        real = w.urgent._post

        async def fails(request, user_id):
            if user_id == 'alice':
                raise ValueError('INV-1 PT Contoh')
            await real(request, user_id)

        with patch.object(w.urgent, '_post', fails), patch.object(w.urgent, 'log') as log:
            assert await w.post() == [] and sum('TEMU40' in text for text in (await w.messages('bob')).values()) == 1
        assert 'ValueError' in str(log.mock_calls) and 'INV-1' not in str(log.mock_calls)
        for target, name in ((w.urgent.Chats, 'append_wilo_message'), (w.urgent, 'mark_told')):
            with patch.object(target, name, AsyncMock(side_effect=ValueError)):
                assert await w.post() == [], name
        assert len(await w.post()) == 1 and await w.post() == []

    async with Watch() as w:
        # Not while it is tested, not after someone marked it as wrong, and not when it is off again.
        await w.switch(container_delayed=['alice'])
        await w.late(30)
        assert 'container_delayed' in await w.seen() and await w.post() == [] and await w.push() is None
        assert await w.urgent._waiting(int(w.clock.time())) == []
        await w.switch(container_delayed='on')
        assert await w.urgent._waiting(int(w.clock.time())) == ['alice']
        assert (await w.judge('TEMU30')).status_code == 200
        assert await w.urgent._waiting(int(w.clock.time())) == [] == await w.post()
        await w.late(31, at=START + NEXT)
        await w.switch(container_delayed='off')
        assert await w.post() == [] and await w.push() is None
        # Testers saw it for days. When everyone gets this source, that is no news to them.
        await w.switch(container_delayed=['alice'])
        await w.check(START + DAY + 2 * NEXT)
        await w.switch(container_delayed='on')
        assert await w.post() == []
        await w.late(31, 32, at=START + DAY + 3 * NEXT)
        [text] = await w.post()
        assert '(1): [TEMU32]' in text

    async with Watch() as w:
        # The background scheduler looks.
        from open_webui.utils import automations, wilo

        ran = asyncio.Event()
        with (
            patch.object(w.urgent, 'post_urgent', AsyncMock(side_effect=lambda _app: ran.set())),
            patch.object(wilo, 'claim_due_wilo_briefs', AsyncMock(return_value=[])),
        ):
            scheduler = asyncio.create_task(automations.scheduler_worker_loop(w.app))
            try:
                await asyncio.wait_for(ran.wait(), timeout=5)
            finally:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)


async def _check_devices():
    """Each browser is switched on by its owner, only at a known push service, and gets an empty push."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import ec

    async with Watch() as w:
        view = await w.push()
        assert view.keys() == {'key', 'devices', 'chat'} and (view['devices'], view['chat']) == ([], w.chat_of('alice'))
        point = base64.urlsafe_b64decode(view['key'] + '=')
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        for endpoint in (
            'http://fcm.googleapis.com/x', 'https://fcm.googleapis.com.evil.test/x', 'https://evil.test/fcm.googleapis.com',
            'https://a@fcm.googleapis.com/x', 'https://fcm.googleapis.com:8443/x', 'https://notify.windows.com.evil.test/x',
            'https://127.0.0.1/x', 'https://fcm.googleapis.com/a b', 'https://fcm.googleapis.com/' + 'a' * 1000, '',
        ):
            assert (await w.device(endpoint)).status_code == 400, endpoint
        response = await w.device(FCM)
        assert response.status_code == 200 and response.json()['push']['devices'] == [FCM]
        assert response.headers['cache-control'] == 'no-store' and (await w.device(FCM, user='admin')).status_code == 404
        assert (await w.device(BOB, user='bob')).status_code == 200
        for endpoint in (APPLE, 'https://wns2-sg2p.notify.windows.com/w/?token=x%3d', 'https://updates.push.services.mozilla.com/wpush/v2/x'):
            assert (await w.device(endpoint)).status_code == 200, endpoint
        await w.device(FCM)
        assert len((await w.push())['devices']) == 4 and (await w.push('bob'))['devices'] == [BOB]
        # The key stays the same for as long as the server's secret does.
        assert w.urgent._public_key() == view['key']
        with patch.object(w.urgent, 'WEBUI_SECRET_KEY', 'another'):
            assert w.urgent._public_key() != view['key']

        # A push says nothing and proves which server sent it. Google may be down without stopping Apple.
        w.answers = {FCM: None, APPLE: 410, 'https://updates.push.services.mozilla.com/wpush/v2/x': 500}
        await w.late(30)
        assert len(await w.post()) == 1 and len(w.pushes) == 4 and BOB not in [url for url, _ in w.pushes]
        for url, headers in w.pushes:
            assert headers['TTL'] == '14400'
            token, key = re.fullmatch(r'vapid t=([^,]+), k=(.+)', headers['Authorization']).groups()
            origin = 'https://' + url.split('/')[2]
            claims = jwt.decode(token, public, algorithms=['ES256'], audience=origin, options={'verify_exp': False})
            assert key == view['key'] and claims['exp'] == int(w.clock.time()) + 12 * 3600
            assert claims['sub'].startswith(('https://', 'mailto:')), claims
        # Only the browser that is gone for good is forgotten.
        assert APPLE not in (await w.push())['devices'] and len((await w.push())['devices']) == 3
        w.pushes.clear()
        assert await w.post() == [] == w.pushes

        # A shared computer notifies whoever switched it on last. Nobody switches off someone else's.
        assert (await w.device(FCM, user='bob')).status_code == 200
        assert FCM not in (await w.push())['devices'] and FCM in (await w.push('bob'))['devices']
        assert (await w.device(FCM, on=False)).status_code == 200 and FCM in (await w.push('bob'))['devices']
        assert (await w.device(FCM, on=False, user='bob')).json()['push']['devices'] == [BOB]
        # The oldest makes room.
        for number in range(12):
            w.clock.set(START + HOUR + number * NEXT)
            assert (await w.device(f'https://fcm.googleapis.com/{number}')).status_code == 200
        assert sorted((await w.push())['devices']) == sorted(f'https://fcm.googleapis.com/{number}' for number in range(2, 12))
        # They go when someone deletes Wilo's chat, and with the account.
        await w.edit('bob', wilo_next_brief_at=None)
        await w.work._forget(int(w.clock.time()))
        from open_webui.models.wilo import WiloDevice, delete_wilo_work
        from sqlalchemy import select

        async with w.db() as db:
            assert list(await db.scalars(select(WiloDevice.user_id))) == ['alice'] * 10
            await delete_wilo_work('alice', db)
            await db.commit()
        assert (await w.push())['devices'] == []


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_check_posts, _check_devices):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-urgent-') as directory:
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
