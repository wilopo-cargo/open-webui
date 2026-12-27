"""Customers who wait for an answer on WhatsApp: what counts as waiting, whose customer it is, and rounds that fail.

Zernio is a small server on this machine. The groups and ERP answer in the shape of the real servers.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_sources import Office, Shop, row  # noqa: E402
from test_wilo_work import DAY, HOUR, NEXT, START, migrated  # noqa: E402

MINUTE = HOUR / 60
TEN = timedelta(minutes=10, seconds=1)
KEY = 'kunci-zernio'
NOON = START + 5 * HOUR  # Friday 14.00.
TOOLS = {'connections': ['zernio', 'groups']}


def test_wilo_waiting():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def connection(id, url, **change):
    return {
        'type': 'mcp', 'url': url, 'auth_type': 'bearer', 'key': KEY, 'config': {'enable': True},
        'info': {'id': id, 'name': id.title()}, **change,
    }


class Zernio:
    """The parts of API v2 that Wilo reads, over HTTP. Any other request fails the test."""

    def __init__(self, clock):
        self.clock, self.accounts, self.chats, self.asked = clock, {'nomor-1': 'connected'}, {}, []
        self.broken, self.failed, self.page_size = {}, 0, 100

    def chat(self, id, *messages, phone=None, account='nomor-1', **change):
        """Messages are (time, text), from the customer, or (time, text, sentVia) from the office. The last one is newest."""
        rows = []
        for at, text, *via in messages:
            rows.append({'direction': 'outgoing' if via else 'incoming', 'message': text, 'sentAt': at.astimezone(UTC).isoformat(),
                         'sentVia': via[0] if via else None, 'attachments': []})
        self.chats[id] = {
            'id': id, 'accountId': account, 'participantId': phone or id, 'updatedAt': self.clock.now.astimezone(UTC).isoformat(),
            'messages': rows, **change,
        }
        return rows

    async def __call__(self, request):
        from aiohttp import web

        assert request.method == 'GET' and request.headers['Authorization'] == f'Bearer {KEY}'
        path, query = request.path.removeprefix('/v2'), dict(request.query)
        self.asked.append(path)
        if status := self.broken.get(path):
            return web.json_response({'error': {}}, status=status) if status != 200 else web.Response(text='<html>')
        start, extra = int(query.pop('cursor', 0)), {}
        if path == '/accounts':
            assert query == {'platform': 'whatsapp'}
            rows, size = [{'id': id, 'status': status} for id, status in self.accounts.items()], 50
        elif path == '/conversations':
            since, size = datetime.fromisoformat(query['updatedSince']), self.page_size
            assert since.tzinfo and query['platform'] == 'whatsapp' and query['limit'] == '100'
            rows = sorted(
                ({key: value for key, value in chat.items() if key != 'messages'} for chat in self.chats.values()
                 if chat['accountId'] == query['accountId'] and datetime.fromisoformat(chat['updatedAt']) >= since),
                key=lambda chat: chat['updatedAt'],
            )
            last = start + size >= len(rows)
            extra = {'meta': {'accountsFailed': self.failed},
                     'sync': {'nextUpdatedSince': (self.clock.now - MINUTE).astimezone(UTC).isoformat() if last else None}}
        else:
            _, _, id, _ = path.split('/')
            assert query == {'sort': 'sent-desc', 'limit': '20'}
            rows, size, extra = self.chats[id]['messages'][::-1], 20, {'sortApplied': 'sent-desc'}
        more = len(rows) > start + size
        return web.json_response({
            'data': rows[start:start + size], 'pagination': {'hasMore': more, 'nextCursor': str(start + size) if more else None}, **extra,
        })


class Groups:
    """`list_messages_in_range` of whatsapp-mcp-ts, which answers with JSON as text, also while its phone is offline."""

    def __init__(self, clock):
        self.clock, self.names, self.rows, self.down, self.size, self.open, self.calls = clock, {}, [], False, 1000, 0, 0
        self.refuse, self.asked = set(), []

    def group(self, jid, name, *messages):
        """Messages are (time, sender, text). The sender 'Me' is the connected number itself."""
        self.names[jid] = name
        self.rows = [row for row in self.rows if row[0] != jid] + [(jid, *message) for message in messages]

    async def connect(self, request, id, user, extra_params, chosen):
        assert id == 'groups' and user is None and extra_params == {} and chosen['key'] == KEY
        if self.down:
            raise RuntimeError('down')
        self.open += 1
        return SimpleNamespace(call_tool_raw=self.call, disconnect=self.disconnect), []

    async def disconnect(self):
        self.open -= 1

    async def call(self, name, args):
        if name == 'list_group_members':
            self.asked.append(args['chat_jid'])
            return {'isError': True} if args['chat_jid'] in self.refuse else {'content': []}
        assert name == 'list_messages_in_range' and args['groups_only'] is True and args['limit'] == 1000
        self.calls += 1
        since, until = (datetime.fromisoformat(args[key]) for key in ('since', 'until'))
        assert until - since == 14 * DAY
        rows = sorted((r for r in self.rows if since <= r[1] < until), key=lambda r: (r[0], r[1]))
        start, chats = args['page'] * self.size, {}
        for jid, at, sender, text in rows[start:start + self.size]:
            chat = chats.setdefault(jid, {'chat_jid': jid, 'chat_name': self.names[jid], 'messages': []})
            chat['messages'].append({
                'id': 'x', 'time': at.astimezone(UTC).isoformat().replace('+00:00', 'Z'), 'sender': sender,
                'sender_jid': None if sender == 'Me' else f'{sender}@lid', 'text': text,
            })
        more = len(rows) > start + self.size
        return {'content': [{'type': 'text', 'text': json.dumps({
            'total_messages': len(rows), 'page': args['page'], 'has_more': more, 'next_page': args['page'] + 1 if more else None,
            'messages_by_chat': list(chats.values()),
        })}]}


class Branch(Office):
    """Also `customer_match`: which of an employee's own customers a number or a group's name belongs to."""

    def __init__(self):
        super().__init__()
        self.customers, self.matched, self.unmatched = {}, [], None
        self.tools.append({'name': 'customer_match'})

    def owns(self, employee, chat, id, name):
        self.customers[employee, chat] = (str(id), name)

    async def call(self, user_id, name, args):
        if name != 'customer_match':
            return await super().call(user_id, name, args)
        assert list(args) == ['chats'] and len(args['chats']) <= 100 and all(0 < len(chat) <= 200 for chat in args['chats'])
        self.matched.append((user_id, args['chats']))
        if self.unmatched:
            return self.unmatched
        employee = self.employees[user_id]
        return {'structuredContent': {'employee_id': employee, 'fetched_at': 'x', 'matches': [
            {'chat': chat, 'customer_id': self.customers[employee, chat][0], 'customer': self.customers[employee, chat][1]}
            for chat in args['chats'] if (employee, chat) in self.customers
        ]}}


class Desk(Shop):
    """Alice and Bob look after customers. Both WhatsApp connections are chosen."""

    async def __aenter__(self):
        from aiohttp import web

        await super().__aenter__()
        from open_webui.models.config import Config
        from open_webui.utils import tools, wilo_waiting

        self.erp, self.waiting, self.config = Branch(), wilo_waiting, Config
        self.patches.enter_context(patch.object(tools, 'connect_mcp_server', self.erp.connect))
        self.zernio, self.groups = Zernio(self.clock), Groups(self.clock)
        app = web.Application()
        app.router.add_route('*', '/{path:.*}', self.zernio)
        self.server = web.AppRunner(app)
        await self.server.setup()
        site = web.TCPSite(self.server, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        for target, name, value in (
            (wilo_waiting, 'ZERNIO_API', f'http://127.0.0.1:{port}/v2'), (wilo_waiting, 'ZERNIO_SPACING', 0),
            (wilo_waiting, 'datetime', self.clock.datetime()), (wilo_waiting, 'time', self.clock.time),
            (tools, '_connect_mcp_server', self.groups.connect),
        ):
            self.patches.enter_context(patch.object(target, name, value))
        await Config.upsert({'tool_server.connections': [
            connection('zernio', 'https://mcp.zernio.com/mcp'), connection('groups', 'http://whatsapp-mcp:8000/mcp'),
            connection('erp', 'https://erp.test/mcp', auth_type='oauth_2.1'), connection('mati', 'https://x.test/mcp', config={'enable': False}),
        ]})
        await self.choose('on')
        return self

    async def __aexit__(self, *exc):
        from open_webui.utils.session_pool import close_session

        await super().__aexit__(*exc)
        await close_session()
        await self.server.cleanup()

    async def choose(self, mode, testers=(), **setting):
        response = await self.request('POST', '/configs/wilo/sources', 'admin', json={
            'wa_waiting': {'mode': mode, 'testers': list(testers), **(setting or TOOLS)},
        })
        assert response.status_code == 200, response.text
        assert KEY not in response.text
        return response.json()

    async def read(self, at=None):
        """One round of the scheduler. Returns what Zernio was asked."""
        if at:
            self.clock.set(at)
        self.zernio.asked.clear()
        await self.waiting.read_due_chats(self.app)
        assert self.groups.open == 0
        return list(self.zernio.asked)

    async def states(self):
        from open_webui.models.wilo import WiloChannel
        from sqlalchemy import select

        async with self.db() as db:
            return {channel.id: channel.state for channel in await db.scalars(select(WiloChannel))}

    async def waits(self):
        """Who waits, by phone number or group name, with the time the wait began."""
        return {
            chat: f'{datetime.fromtimestamp(began, START.tzinfo):%H.%M}'
            for state in (await self.states()).values() for part in state.values() for chat, began, _ in part['waiting'].values()
        }

    async def notes(self, user='alice'):
        return {item['title']: item['note'] for item in (await self.seen(user)).get('wa_waiting', {'rows': []})['rows']}


def _migration_check():
    from open_webui.models.wilo import WiloChannel

    with migrated(WiloChannel):
        pass


async def _check_waiting():
    """What counts as an answer, and what needs none."""
    async with Desk() as w:
        def at(hour, minute=0, second=0):
            return NOON.replace(hour=hour, minute=minute, second=second)

        ask = (at(10), 'Barang saya sampai mana?')
        cases = {
            'nobody answered': ([ask], '10.00'),
            'someone answered': ([ask, (at(11), 'Sudah di Jakarta', 'human')], None),
            'answered through the API': ([ask, (at(11), 'Sudah di Jakarta', 'api')], None),
            'thanks after the answer': ([ask, (at(11), 'Sudah', 'human'), (at(11, 5), 'Ok, terima kasih kak 🙏')], None),
            'only emoji after the answer': ([ask, (at(11), 'Sudah', 'human'), (at(11, 5), '👍🏻')], None),
            'a question after the answer': ([ask, (at(11), 'Sudah', 'human'), (at(11, 15), 'Biayanya?'), (at(11, 20), 'ok')], '11.15'),
            'a question mark': ([ask, (at(11), 'Sebentar', 'human'), (at(11, 30), '?')], '11.30'),
            'okay with a question': ([ask, (at(11), 'Sudah', 'human'), (at(11, 40), 'ok kapan dikirim')], '11.40'),
            'the automatic greeting of the app': ([ask, (at(10, 0, 3), 'Halo, kami segera membalas', None)], '10.00'),
            'a person in the app': ([ask, (at(10, 5), 'Sudah di Jakarta', None)], None),
            'a person after the greeting': ([ask, (at(10, 0, 3), 'Halo', None), (at(10, 9), 'Sudah', None)], None),
            'a person who is quick after a reminder': ([ask, (at(10, 5), 'Halo kak?'), (at(10, 5, 6), 'Sudah', None)], None),
            'the greeting between two messages': ([(at(10, 0, 0), 'Halo'), (at(10, 0, 2), 'Mau tanya'), (at(10, 0, 4), 'Halo', None)], '10.00'),
            'the greeting that comes back': ([ask, (at(10, 0, 2), 'Halo', None), (at(10, 30), 'Kak?'), (at(10, 30, 2), 'Halo', None)], '10.00'),
            'two pictures from the app': ([ask, (at(10, 0, 5), '', None), (at(10, 5), '', None)], None),
            'a broadcast': ([ask, (at(11), 'Promo', 'broadcast')], '10.00'),
            'more than one page': ([(at(10, minute), f'Pesan {minute}') for minute in range(25)], '10.00'),
            'an answer on the second page': ([ask, (at(10, 1), 'Ya', 'human'), *((at(11, n), 'Halo?') for n in range(30))], '11.00'),
            'older than two weeks': ([(NOON - 15 * DAY, 'Halo?')], None),
        }
        phones = {}
        for number, (name, (messages, _)) in enumerate(cases.items()):
            phones[f'62812000000{number:02}'] = name
            w.zernio.chat(f'chat-{number}', *messages, phone=f'+62812000000{number:02}')
        extra = {
            'deleted': {'isDeleted': True}, 'file': {'message': None, 'attachments': [{'type': 'image'}]},
            'sticker': {'message': None, 'attachments': [{'type': 'sticker'}]},
        }
        for number, (id, change) in enumerate(extra.items(), len(cases)):
            w.zernio.chat(id, (at(12), 'Halo?'), phone=f'62812000000{number:02}')[0].update(change)
            phones[f'62812000000{number:02}'] = id
        w.zernio.chat('failed', ask, (at(11), 'Sudah', 'human'), phone='6281200000090')[1]['deliveryStatus'] = 'failed'
        phones['6281200000090'] = 'failed'
        w.zernio.chat('group', ask, phone='6281200000091', isGroup=True)
        w.zernio.chat('no-phone', ask, phone='12345@lid')
        asked = await w.read(NOON)
        expected = {name: began for name, (_, began) in cases.items() if began} | {'file': '12.00', 'failed': '10.00'}
        assert {phones[phone]: began for phone, began in (await w.waits()).items()} == expected
        assert not [path for path in asked if 'group' in path or 'no-phone' in path]
        # Never what they wrote.
        assert 'Barang' not in json.dumps(await w.states())


async def _check_groups():
    """The marking in the name says whose group it is, and whoever writes in the groups of two customers is staff."""
    async with Desk() as w:
        w.groups.size = 3  # A chat can continue on the next page.
        two = NOON - 4 * HOUR
        w.groups.group('1@g.us', 'GRUP 88/WC-CONTOH', (two - DAY, 'doni', 'Pagi'), (two, 'anita', 'Kapan sampai?'), (two + MINUTE, 'istri', 'Iya kak'))
        w.groups.group('2@g.us', '123/WC-CONTOH Wilopo', (two, 'anita', 'Yang ini juga ya?'), (two + HOUR, 'doni', 'Siap'))
        w.groups.group('3@g.us', '(88/WC-CONTOH3)  Tono', (two, 'tono', 'Invoice?'), (two + HOUR, 'Me', 'Sudah dikirim'), (two + HOUR, 'tono', '[Sticker]'))
        w.groups.group('4@g.us', '88/WC-MISAL', (two, 'yudi', 'Halo'), (two + HOUR, 'doni', 'Halo'), (two + 2 * HOUR, 'yudi', '[Image]'))
        w.groups.group('5@g.us', 'Tim Gudang', (two, 'sari', 'Stok?'))
        w.groups.group('6@g.us', '88/WC-TIRUAN', (two, 'lina', 'Halo'), (two + HOUR, 'sari', 'Halo juga'))
        w.groups.group('7@g.us', '*123/WC-CONTOH3*, Tono', (two + 2 * MINUTE, 'tono', 'Yang ini?'))
        w.groups.refuse = {'4@g.us'}  # The number left the group with the newest message. The next one answers.
        await w.read(NOON)
        # Anita and Tono have two groups, but one marking. Sari is staff, because she also writes in a group without a customer.
        assert await w.waits() == {'GRUP 88/WC-CONTOH': '10.00', '88/WC-MISAL': '12.00', '*123/WC-CONTOH3*, Tono': '10.02'}
        assert w.groups.calls > 3 and len(w.groups.asked) == 2 and w.groups.asked[0] == '4@g.us'
        report = {row['id']: row for row in (await w.request('GET', '/configs/wilo/sources', 'admin')).json()['connections']}
        assert report['groups'] == {'id': 'groups', 'name': 'Groups', 'read_at': int(NOON.timestamp()), 'waiting': 3, 'unmarked': ['Tim Gudang']}

        w.erp.owns('101', 'GRUP 88/WC-CONTOH', 7, 'Anita (88/WC-CONTOH)')
        await w.check()
        assert await w.notes() == {'Anita (88/WC-CONTOH)': 'menunggu sejak 8 Jan pukul 10.00 di grup GRUP 88/WC-CONTOH'}
        # Someone answers in the group.
        w.groups.group('1@g.us', 'GRUP 88/WC-CONTOH', (two, 'anita', 'Kapan sampai?'), (NOON, 'doni', 'Besok ya'))
        await w.read(NOON + TEN)
        await w.check(NOON + NEXT)
        assert await w.notes() == {} and await w.notes('bob') == {}
        # With its phone offline the server still answers from its own copy. That is no news.
        w.groups.refuse = set(w.groups.names)
        await w.read(NOON + HOUR)
        assert (await w.states())['groups']['groups']['read_at'] == int((NOON + TEN).timestamp())

    # A wait keeps its beginning after two weeks, so nobody is told about it again. It ends when its last message is that old.
    async with Desk() as w:
        old = NOON - 13 * DAY
        w.groups.group('1@g.us', '88/WC-CONTOH', (old, 'anita', 'Kapan sampai?'), (NOON - 2 * DAY, 'anita', 'Halo?'))
        w.zernio.chat('c1', (old, 'Kapan sampai?'), (NOON - 2 * DAY, 'Halo?'), phone='6281200000001')
        w.erp.owns('101', '88/WC-CONTOH', 7, 'Anita')
        w.erp.owns('101', '6281200000001', 8, 'PT Satu')
        await w.read(NOON)
        await w.check()
        first = sorted(key for key in await w.items() if key.startswith('wa_waiting'))
        assert len(first) == 2 and 'Anita' in await w.brief()
        later = NOON + 3 * DAY
        w.zernio.chats['c1']['updatedAt'] = later.astimezone(UTC).isoformat()  # Someone only opened it.
        await w.read(later)
        await w.check(later)
        assert sorted(key for key in await w.items() if key.startswith('wa_waiting')) == first
        assert sorted(await w.notes()) == ['Anita', 'PT Satu'] and await w.brief() is None
        end = NOON + 13 * DAY
        await w.read(end)
        await w.check(end)
        assert await w.waits() == {} == await w.notes()

    # Nobody could read the groups for longer than that. The old wait was answered meanwhile, so the new question is its own.
    async with Desk() as w:
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - DAY, 'anita', 'Halo?'))
        await w.read(NOON)
        later = NOON + 17 * DAY
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - DAY, 'anita', 'Halo?'), (NOON + MINUTE, 'Me', 'Ya'), (later - HOUR, 'anita', 'Baru?'))
        await w.read(later)
        assert await w.waits() == {'88/WC-CONTOH': '13.00'}


async def _check_people():
    """People see their own customers, after two working hours, until someone answers."""
    async with Desk() as w:
        w.erp.owns('101', '6281200000001', 41, 'PT Satu (88/WC-SATU)')
        w.erp.owns('101', '6281200000002', 42, 'PT Dua (88/WC-DUA)')
        w.erp.owns('102', '6281200000003', 43, 'PT Tiga (88/WC-TIGA)')
        for number, at in ((1, NOON - 4 * HOUR), (2, NOON - HOUR), (3, NOON - 5 * HOUR), (4, NOON - 5 * HOUR)):
            w.zernio.chat(f'c{number}', (at, 'Halo?'), phone=f'628120000000{number}')
        await w.read(NOON)
        await w.check()
        # The number nobody knows is asked about, and shown to nobody.
        assert sorted(w.erp.matched) == [(user, ['6281200000003', '6281200000004', '6281200000001']) for user in ('alice', 'bob')]
        assert await w.notes() == {'PT Satu (88/WC-SATU)': 'menunggu sejak 8 Jan pukul 10.00'}
        assert await w.notes('bob') == {'PT Tiga (88/WC-TIGA)': 'menunggu sejak 8 Jan pukul 09.00'}
        assert (await w.seen())['wa_waiting']['rows'][0]['url'] == 'https://work.wilopocargo.com/customer/41/show'
        text = await w.brief()
        assert text.endswith('- Customer menunggu balasan WhatsApp (1): [PT Satu (88/WC-SATU)](https://work.wilopocargo.com/customer/41/show) menunggu sejak 8 Jan pukul 10.00')

        # An hour later the second one waits two hours too. It comes with the other sources, and before them.
        await w.switch(invoice_overdue='on')
        w.erp.give('101', 'invoice_overdue', row(1))
        await w.read(NOON + HOUR + MINUTE)
        await w.check(NOON + HOUR + MINUTE)
        assert list(await w.seen()) == ['wa_waiting', 'invoice_overdue']
        assert sorted(w.erp.asked) == [('alice', ['invoice_overdue']), ('bob', ['invoice_overdue'])]
        assert list(await w.notes()) == ['PT Satu (88/WC-SATU)', 'PT Dua (88/WC-DUA)']
        assert 'PT Dua' in (text := await w.brief()) and 'PT Satu' not in text

        # Answered: gone. A new question is a new wait, and is told again.
        w.clock.set(NOON + 2 * HOUR)
        w.zernio.chat('c1', (NOON - 4 * HOUR, 'Halo?'), (NOON + HOUR, 'Halo', 'human'), phone='6281200000001')
        w.zernio.chat('c2', (NOON - HOUR, 'Halo?'), (NOON + HOUR, 'Halo', 'human'), phone='6281200000002')
        w.zernio.chat('c3', (NOON - 5 * HOUR, 'Halo?'), (NOON + HOUR, 'Halo', 'human'), phone='6281200000003')
        w.zernio.chat('c4', (NOON - 5 * HOUR, 'Halo?'), (NOON + HOUR, 'Halo', 'human'), phone='6281200000004')
        await w.read()
        await w.check()
        assert await w.notes() == {} == await w.notes('bob')
        assert sorted(w.erp.matched[-2:]) == [('alice', []), ('bob', [])]
        monday = START + 3 * DAY
        w.clock.set(START + 8 * HOUR)
        w.zernio.chat('c1', (START + 7 * HOUR, 'Satu lagi kak?'), phone='6281200000001')
        await w.read(monday - 2.4 * HOUR)
        await w.check(monday - 2 * HOUR)
        assert await w.notes() == {'PT Satu (88/WC-SATU)': 'menunggu sejak 8 Jan pukul 16.00'}
        assert 'PT Satu' in await w.brief()

        # ERP cannot say whose these are. Everything else is still saved, and this list stays as it was.
        w.erp.unmatched = {'isError': True}
        w.erp.give('101', 'invoice_overdue', row(2))
        await w.check(monday - HOUR)
        assert await w.titles_of('invoice_overdue') == ['INV-2 PT Contoh'] and len(await w.notes()) == 1
        w.erp.unmatched = None

        # Someone who may no longer see customers in V3 loses the list at once.
        w.erp.tools = [tool for tool in w.erp.tools if tool['name'] != 'customer_match']
        await w.check(monday)
        assert await w.notes() == {}


async def _check_rounds():
    """Only what changed is read again. A round that fails goes on where it stopped, and closes nothing."""
    async with Desk() as w:
        w.erp.owns('101', '6281200000001', 41, 'PT Satu')
        w.zernio.chat('lama', (NOON - 6 * DAY, 'Halo?'), phone='6281200000009', updatedAt=(NOON - 6 * DAY).astimezone(UTC).isoformat())
        for number in range(1, 5):
            w.clock.set(NOON - HOUR + number * MINUTE)
            w.zernio.chat(f'c{number}', (NOON - 4 * HOUR, 'Halo?'), phone=f'628120000000{number}')
        w.zernio.page_size = 3
        def read(*numbers):
            return ['/accounts', '/conversations', *(f'/conversations/c{number}/messages' for number in numbers)]

        assert await w.read(NOON) == [*read(1, 2, 3), '/conversations', '/conversations/c4/messages']  # Three days back.
        assert await w.read(NOON + MINUTE) == []  # Not again within ten minutes.
        assert await w.read(NOON + TEN) == read()
        await w.check(NOON + TEN)
        assert list(await w.notes()) == ['PT Satu']

        def change(*numbers, answer=()):
            """These chats changed a second after each other. Nobody answered, except where the test says so."""
            for number in numbers:
                w.clock.set(w.clock.now + MINUTE / 60)
                messages = [(NOON - 4 * HOUR, 'Halo?'), *([(NOON, 'Halo', 'human')] if number in answer else [])]
                w.zernio.chat(f'c{number}', *messages, phone=f'628120000000{number}')
            w.clock.set(w.clock.now + 2 * MINUTE)  # Zernio lists the last minute again next time.

        def broken(*numbers, status=500):
            w.zernio.broken = {f'/conversations/c{number}/messages': status for number in numbers}

        async def waiting():
            return ''.join(sorted(phone[-1] for phone in await w.waits()))

        # The third chat cannot be read. The others are, and what was known about it stays until it can be read again.
        w.clock.set(NOON + 2 * TEN)
        change(1, 2, 3, 4, answer=(4,))
        broken(3)
        assert await w.read() == [*read(1, 2, 3), '/conversations', '/conversations/c4/messages'] and await waiting() == '123'
        broken(3, status=200)  # Not JSON.
        assert await w.read(w.clock.now + TEN) == read(3) and await waiting() == '123'
        broken()
        change(5)
        w.zernio.chats['c3']['messages'].append({**w.zernio.chats['c3']['messages'][0], 'direction': 'outgoing', 'sentVia': 'human', 'sentAt': NOON.isoformat()})
        assert await w.read(w.clock.now + TEN) == read(5, 3) and await waiting() == '125'

        # Three in a row: it is Zernio. The next round goes on after them, and comes back to them.
        change(1, 2, 3, 4, 5, answer=(3, 4, 5))
        broken(1, 2, 3, 4, 5)
        before = (await w.states())['zernio']['nomor-1']['read_at']
        assert await w.read(w.clock.now + TEN) == read(1, 2, 3)
        assert (await w.states())['zernio']['nomor-1']['read_at'] == before and await waiting() == '125'
        broken()
        w.zernio.page_size = 100
        assert await w.read(w.clock.now + TEN) == read(3, 4, 5, 1, 2) and await waiting() == '12'

        # Zernio is down, refuses the key, answers that it could not read the number, or wants fewer requests.
        fine = w.clock.now
        await w.check()
        for down in ({'broken': {'/accounts': 401}}, {'broken': {'/conversations': 503}}, {'failed': 1}, {'broken': {'/accounts': 429}}):
            for name, value in down.items():
                setattr(w.zernio, name, value)
            await w.read(w.clock.now + TEN)
            w.zernio.broken, w.zernio.failed = {}, 0
        await w.check()
        assert list(await w.notes()) == ['PT Satu'] and await w.brief()
        change(1)
        broken(1, status=429)
        await w.read(w.clock.now + TEN)
        assert '/conversations/c1/messages' in w.zernio.asked and (await w.states())['zernio']['nomor-1']['again'] == {}

        # After an hour nobody knows. Its customers stay as they were, while the groups go on.
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - 4 * HOUR, 'anita', 'Halo?'))
        w.erp.owns('101', '88/WC-CONTOH', 7, 'Anita')
        w.zernio.broken = {'/accounts': 503}
        late = fine + HOUR + 2 * TEN
        await w.read(late)
        await w.check(late)
        item = (await w.items())['wa_waiting:zernio:nomor-1:c1:' + str(int((NOON - 4 * HOUR).timestamp()))]
        assert sorted(await w.notes()) == ['Anita', 'PT Satu'] and item.last_seen_at < late.timestamp()
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - 4 * HOUR, 'anita', 'Halo?'), (late, 'Me', 'Halo'))
        await w.read(late + TEN)
        await w.check(late + NEXT)
        assert list(await w.notes()) == ['PT Satu']

        # The same for one number that is disconnected, until it is gone. The other goes on. Nobody is told twice.
        w.zernio.broken = {}
        w.zernio.accounts = {'nomor-1': 'disconnected', 'nomor-2': 'connected'}
        w.zernio.chat('d1', (NOON - 4 * HOUR, 'Halo?'), phone='6281200000005', account='nomor-2')
        await w.read(w.clock.now + TEN)
        assert set((await w.states())['zernio']) == {'nomor-1', 'nomor-2'}
        await w.check(w.clock.now + NEXT)
        assert w.erp.matched[-2][1] == ['6281200000005'] and list(await w.notes()) == ['PT Satu']
        assert 'PT Satu' not in (await w.brief() or '')
        w.zernio.accounts = {'nomor-2': 'connected'}
        await w.read(w.clock.now + TEN)
        assert set((await w.states())['zernio']) == {'nomor-2'}

        # Someone answers, and just then the chat cannot be read. Nobody is told that it still waits.
        begin = START + 3 * DAY
        w.clock.set(begin)
        w.zernio.chat('d2', (begin, 'Halo?'), phone='6281200000001', account='nomor-2')
        w.zernio.chat('d3', (begin, 'Halo?'), phone='6281200000002', account='nomor-2')
        w.erp.owns('101', '6281200000002', 42, 'PT Dua')
        await w.read(begin + MINUTE)
        w.clock.set(begin + HOUR)
        w.zernio.chat('d2', (begin, 'Halo?'), (begin + HOUR, 'Ya', 'human'), phone='6281200000001', account='nomor-2')
        w.zernio.broken = {'/conversations/d2/messages': 500}
        await w.read(begin + 2.8 * HOUR)
        await w.check(begin + 3 * HOUR)
        assert '6281200000001' in await w.waits() and list(await w.notes()) == ['PT Dua']
        # Zernio has no number any more, so nobody can wait there.
        w.zernio.accounts = {}
        await w.read(begin + 3.2 * HOUR)
        await w.check(begin + 4 * HOUR)
        assert await w.notes() == {}

        # Two workers: one round.
        w.clock.set(w.clock.now + 2 * TEN)
        w.zernio.asked.clear()
        first, second = await asyncio.gather(w.waiting._claim('zernio', int(w.clock.time())), w.waiting._claim('zernio', int(w.clock.time())))
        assert (first is None) != (second is None)

    async with Desk() as w:
        for at, reads in (
            (START - 2.6 * HOUR, False), (START - 2.5 * HOUR, True), (START + 8.9 * HOUR, True), (START + 9 * HOUR, False), (START + 2 * DAY, False),
        ):
            assert bool(await w.read(at)) is reads, at


async def _check_settings():
    """The admin chooses among connections with a shared key, and nothing is kept of one that is not used."""
    async with Desk() as w:
        w.zernio.chat('c1', (NOON - 4 * HOUR, 'Halo?'), phone='6281200000001')
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - 4 * HOUR, 'anita', 'Halo?'))
        w.erp.owns('101', '6281200000001', 41, 'PT Satu')
        await w.read(NOON)
        answer = await w.choose('shadow', ['alice'], connections=['zernio', 'sudah-dihapus', 'erp'])
        assert [row['id'] for row in answer['connections']] == ['zernio', 'groups']
        assert next(row for row in answer['sources'] if row['source'] == 'wa_waiting')['connections'] == ['zernio']
        assert list(await w.states()) == ['zernio']
        await w.check()
        # In Test only the tester sees it, and nobody is told.
        assert list(await w.notes()) == ['PT Satu'] and await w.brief() is None and w.erp.matched == [('alice', ['6281200000001'])]
        # Saving another source leaves this one alone.
        await w.switch(invoice_due='on')
        assert list(await w.states()) == ['zernio'] and (await w.config.get('wilo.sources'))['wa_waiting']['connections'] == ['zernio']
        # Without any connection nobody waits.
        await w.choose('on', connections=[])
        assert await w.states() == {} and await w.read(NOON + TEN) == []
        await w.check(NOON + NEXT)
        assert await w.notes() == {}
        await w.choose('off')
        assert await w.read(NOON + HOUR) == [] and await w.states() == {}

    # Off and on again. Until Zernio is read once, its list stays, and nobody is told twice. The groups go on.
    async with Desk() as w:
        w.zernio.chat('c1', (NOON - 4 * HOUR, 'Halo?'), phone='6281200000001')
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - 4 * HOUR, 'anita', 'Halo?'))
        w.erp.owns('101', '6281200000001', 41, 'PT Satu')
        w.erp.owns('101', '88/WC-CONTOH', 7, 'Anita')
        await w.read(NOON)
        await w.check()
        assert sorted(await w.notes()) == ['Anita', 'PT Satu'] and await w.brief()
        await w.choose('off')
        await w.choose('on')
        w.groups.group('1@g.us', '88/WC-CONTOH', (NOON - 4 * HOUR, 'anita', 'Halo?'), (NOON, 'Me', 'Ya'))
        for path in ('/accounts', '/conversations'):  # Not even its numbers, and then a number without its chats.
            w.zernio.broken = {path: 503}
            await w.read(w.clock.now + TEN)
            await w.check(w.clock.now + NEXT)
            assert list(await w.notes()) == ['PT Satu'], path
        w.zernio.broken = {}
        await w.read(w.clock.now + TEN)
        await w.check(w.clock.now + NEXT)
        assert list(await w.notes()) == ['PT Satu'] and await w.brief() is None
        # A new number that cannot be read yet does not hold up the other one.
        w.zernio.accounts = {'nomor-1': 'connected', 'baru': 'connected'}
        w.zernio.chat('c1', (NOON - 4 * HOUR, 'Halo?'), (NOON, 'Ya', 'human'), phone='6281200000001')
        for number in range(3):
            w.zernio.chat(f'x{number}', (NOON, 'Halo?'), phone=f'628120000001{number}', account='baru')
        w.zernio.broken = {f'/conversations/x{number}/messages': 500 for number in range(3)}
        await w.read(w.clock.now + TEN)
        await w.check(w.clock.now + NEXT)
        assert 'read_at' not in (await w.states())['zernio']['baru'] and await w.notes() == {}


async def _check_working_hours():
    from open_webui.utils.wilo_waiting import _two_working_hours_ago

    monday, saturday = START + 3 * DAY, START + DAY
    for now, holidays, expected in (
        (START + HOUR + MINUTE, (), START - HOUR + MINUTE), (START + 5 * HOUR, (), START + 3 * HOUR),
        (START + 14 * HOUR, (), START + 6 * HOUR), (monday, (), saturday + 7 * HOUR), (monday, (saturday.date().isoformat(),), START + 7 * HOUR),
    ):
        assert datetime.fromtimestamp(_two_working_hours_ago(now, holidays), START.tzinfo) == expected, now


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_check_working_hours, _check_waiting, _check_groups, _check_people, _check_rounds, _check_settings):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-waiting-') as directory:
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
