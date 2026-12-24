"""More work from ERP: who sees which source, what the brief says about it, and what people say is right or wrong."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_work import DAY, HOUR, MODEL, NEXT, NS, SIGNED_IN, START, World, Erp, migrated  # noqa: E402

MONDAY = START.replace(day=11)
ALL = (
    'invoice_overdue', 'invoice_due', 'quiet_customer', 'deal_late', 'lead_idle', 'finance_cleanup', 'container_delayed',
    'container_arrived', 'no_owner',
)


def test_wilo_sources():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def row(number, key=None, label=None, customer='PT Contoh', state='1-30', date='2027-01-02', count=0, owing=0):
    return {
        'key': key or f'{number}:{state}', 'record_id': str(number), 'label': f'INV-{number}' if label is None else label,
        'customer_id': '7', 'customer': customer, 'state': state, 'date': date, 'count': count, 'owing': owing,
    }


class Office(Erp):
    """Also the `work_items` contract of wilopo-service: each employee's own work, by source."""

    def __init__(self):
        super().__init__()
        self.offer(ALL)
        self.work, self.status, self.truncated, self.asked, self.broken = {}, {}, set(), [], None

    def offer(self, known):
        schema = {'properties': {'sources': {'items': {'enum': list(known)}}}}
        self.tools = [{'name': 'task_list'}, {'name': 'work_items', 'parameters': schema}]

    def give(self, employee, source, *rows):
        self.work[employee, source] = list(rows)

    async def call(self, user_id, name, args):
        if name != 'work_items':
            return await super().call(user_id, name, args)
        assert list(args) == ['sources']
        self.asked.append((user_id, args['sources']))
        if self.broken:
            return self.broken
        employee = self.employees[user_id]
        return {'structuredContent': {'employee_id': employee, 'as_of': '2027-01-08', 'fetched_at': 'x', 'sources': [
            {
                'source': name, 'status': (status := self.status.get(name, 'ok')), 'truncated': name in self.truncated,
                'items': self.work.get((employee, name), []) if status == 'ok' else [],
            } for name in args['sources']
        ]}}


class Shop(World):
    """Alice and Bob with ERP connected. No source is on yet."""

    def __init__(self):
        super().__init__()
        self.erp = Office()

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.utils import wilo_sources

        self.sources = wilo_sources
        self.patches.enter_context(patch.object(wilo_sources, 'datetime', self.clock.datetime()))
        self.patches.enter_context(patch.object(wilo_sources, 'time', self.clock.time))
        return self

    async def switch(self, **modes):
        """Set sources as the admin does. A list of testers means Test."""
        form = {
            name: {'mode': 'shadow', 'testers': mode} if isinstance(mode, list) else {'mode': mode} for name, mode in modes.items()
        }
        response = await self.request('POST', '/configs/wilo/sources', 'admin', json=form)
        assert response.status_code == 200, response.text
        return {row['source']: row for row in response.json()['sources']}

    async def seen(self, user='alice'):
        """What Aktivitas shows, by source."""
        return {part['source']: part for part in (await self.activity(user))['sources']}

    async def titles_of(self, source, user='alice'):
        return [item['title'] for item in (await self.seen(user)).get(source, {'rows': []})['rows']]

    async def judge(self, title, verdict='wrong', why='Sudah lunas', user='alice', owner='alice'):
        id = next(item.id for item in (await self.items(owner)).values() if item.title == title)
        return await self.request('POST', f'/chats/wilo/items/{id}', user, json={'verdict': verdict, 'why': why})

    async def brief(self, user='alice', *, posts=True):
        """The brief's part about these sources now. With posts it reaches the chat, and otherwise that fails."""
        activity = {}
        text = await self.sources.brief_sources(user, self.clock.now, activity)
        if posts:
            async with self.db() as db:
                await self.sources.mark_told(db, user, activity)
                await db.commit()
        return text


def _migration_check():
    from open_webui.models.wilo import WiloItem

    with migrated(WiloItem):
        pass


async def _check_switches():
    """Off asks nothing, Test shows it to the chosen people only, and On to everyone it belongs to."""
    async with Shop() as w:
        w.erp.give('101', 'invoice_overdue', row(1), row(2, state='91+', date='2026-09-01'))
        w.erp.give('102', 'invoice_overdue', row(3, customer=''))
        w.erp.assign(9, '101', START - DAY, 'Permintaan V3')
        await w.check()
        assert w.erp.asked == [] and await w.seen() == {}
        await w.switch(invoice_overdue=['alice'])
        await w.check(START + NEXT)
        assert w.erp.asked == [('alice', ['invoice_overdue'])]
        part = (await w.seen())['invoice_overdue']
        assert (part['title'], part['testing'], part['count']) == ('Invoice lewat jatuh tempo', True, 2)
        assert [(item['title'], item['note'], item['url']) for item in part['rows']] == [
            ('INV-1 PT Contoh', 'lewat 1-30 hari, jatuh tempo 2 Jan', 'https://work.wilopocargo.com/invoice/1/show'),
            ('INV-2 PT Contoh', 'lewat lebih dari 90 hari, jatuh tempo 1 Sep 2026', 'https://work.wilopocargo.com/invoice/2/show'),
        ]
        assert await w.seen('bob') == {} and await w.brief() is None
        # The requests are untouched by the other sources, and the other way round.
        assert await w.titles() == ['Permintaan V3']
        await w.switch(invoice_overdue='on', invoice_due='on')
        await w.check(START + 2 * NEXT)
        assert await w.titles_of('invoice_overdue', 'bob') == ['INV-3'] and await w.titles_of('invoice_overdue') == ['INV-1 PT Contoh', 'INV-2 PT Contoh']
        assert not (await w.seen())['invoice_overdue']['testing'] and await w.titles() == ['Permintaan V3']
        await w.switch(invoice_overdue='off')
        assert await w.seen() == {}

        # Only admins, and only sources that exist.
        for user, form, code in (('alice', {}, 401), ('admin', {'gaji': {'mode': 'on'}}, 400), ('admin', {'deal_late': {'mode': 'ya'}}, 422)):
            response = await w.request('POST', '/configs/wilo/sources', user, json=form)
            assert response.status_code == code or user == 'alice' and response.status_code in (401, 403), (user, form)
        response = await w.request('GET', '/configs/wilo/sources', 'admin')
        assert [person['id'] for person in response.json()['people']] == ['alice', 'bob']
        assert {part['mode'] for part in response.json()['sources'] if part['source'] != 'invoice_due'} == {'off'}


async def _check_notes():
    """What each source says about an item, and where it leads."""
    async with Shop() as w:
        given = {
            'invoice_due': (row(1, state='', date='2027-01-09'), 'INV-1 PT Contoh', 'jatuh tempo 9 Jan', 'invoice/1/show'),
            'quiet_customer': (row(2, label=''), 'PT Contoh', 'kiriman terakhir 2 Jan', 'customer/2/show'),
            'deal_late': (row(3, label='Budi', customer=''), 'Budi', 'perkiraan transaksinya 2 Jan', 'lead/3/show'),
            'lead_idle': (row(4, label=''), 'Nomor 4', 'terakhir 2 Jan', 'lead/4/show'),
            'finance_cleanup': (row(5, state='part_paid'), 'INV-5 PT Contoh', 'baru dibayar sebagian, jatuh tempo 2 Jan', 'invoice/5/show'),
            'container_delayed': (row(6, label='TEMU123', state='Delay di pelabuhan', count=3), 'TEMU123', 'Delay di pelabuhan, 3 customer kamu', 'container/6'),
            'container_arrived': (row(7, label='TEMU9', state='', count=2, owing=1), 'TEMU9', 'tiba 2 Jan, 2 customer kamu, 1 masih punya tagihan', 'container/7'),
            'no_owner': (row(8, label='', state='', count=4), 'PT Contoh', 'transaksi terakhir 2 Jan, 4 invoice lewat jatuh tempo', 'customer/8/show'),
        }
        await w.switch(**{name: 'on' for name in given})
        for name, (item, *_) in given.items():
            w.erp.give('101', name, item)
        await w.check()
        seen = await w.seen()
        for name, (_, title, note, page) in given.items():
            [item] = seen[name]['rows']
            assert (item['title'], item['note'], item['url']) == (title, note, f'https://work.wilopocargo.com/{page}'), name
        # Urgent things come first.
        assert next(iter(seen)) == 'container_delayed'
        for state, note in (('no_due_date', 'belum ada tanggal jatuh tempo'), ('91+', 'lewat lebih dari 90 hari, jatuh tempo 2 Jan')):
            assert w.sources._note('finance_cleanup', row(1, state=state, date='' if state == 'no_due_date' else '2027-01-02'), START.date()) == note


async def _check_checks():
    """ERP can fail in many ways. The requests survive all of them, and nothing is closed without an answer about it."""
    async with Shop() as w:
        await w.switch(invoice_overdue='on', deal_late='on')
        w.erp.assign(9, '101', START - DAY, 'Permintaan V3')
        w.erp.give('101', 'invoice_overdue', row(1), row(2))
        w.erp.give('101', 'deal_late', row(3, label='Budi'))
        await w.check()
        both = {'invoice_overdue': ['INV-1 PT Contoh', 'INV-2 PT Contoh'], 'deal_late': ['Budi']}

        async def now(at):
            # A request that came in meanwhile arrives too, whatever happened to the other sources.
            w.erp.assign(100 + len(w.erp.tasks), '101', at, f'Masuk {at}')
            await w.check(at)
            assert (await w.titles())[-1] == f'Masuk {at}', at
            return {name: [item['title'] for item in part['rows']] for name, part in (await w.seen()).items()}

        w.erp.work = {}
        for number, (change, value) in enumerate((
            ('broken', {'isError': True, 'content': [{'type': 'text', 'text': 'x'}]}), ('broken', {'structuredContent': {'sources': 'x'}}),
            ('broken', {'structuredContent': {'employee_id': '101', 'sources': [
                {'source': 'lead_idle', 'status': 'ok', 'truncated': False, 'items': [row(8, label='Tidak diminta')]},
            ]}}),
            ('status', {'invoice_overdue': 'failed', 'deal_late': 'failed'}), ('truncated', {'invoice_overdue', 'deal_late'}),
            ('tools', [{'name': 'task_list'}]),
        ), 1):
            before = getattr(w.erp, change)
            setattr(w.erp, change, value)
            assert await now(START + number * NEXT) == both, change
            setattr(w.erp, change, before)
        # An answer for another employee is nobody's, and neither is work that nobody asked for.
        w.erp.broken = {'structuredContent': {'employee_id': '999', 'sources': [
            {'source': 'deal_late', 'status': 'ok', 'truncated': False, 'items': [row(9, label='Milik orang lain')]},
        ]}}
        assert await now(START + 7 * NEXT) == both
        await w.switch(lead_idle='on')
        assert await now(START + 7 * NEXT) == both
        await w.switch(lead_idle='off')
        w.erp.broken = None
        # ERP that does not know a source yet is asked for the others only.
        w.erp.offer(('deal_late',))
        w.erp.asked.clear()
        w.erp.give('101', 'deal_late', row(3, label='Budi'))
        await w.check(START + 8 * NEXT)
        assert w.erp.asked == [('alice', ['deal_late']), ('bob', ['deal_late'])] or w.erp.asked == [('bob', ['deal_late']), ('alice', ['deal_late'])]
        w.erp.offer(ALL)
        # Gone from V3's list, or not allowed any more: gone here too.
        w.erp.status = {'deal_late': 'not_permitted'}
        w.erp.give('101', 'invoice_overdue', row(2))
        assert await now(START + 9 * NEXT) == {'invoice_overdue': ['INV-2 PT Contoh']}
        # ERP cannot read this source for two days, while the requests still arrive.
        w.erp.status = {'invoice_overdue': 'failed', 'deal_late': 'failed'}
        assert await now(START + DAY) == {'invoice_overdue': ['INV-2 PT Contoh']} and await now(START + 3 * DAY) == {}
        w.erp.status = {}
        assert await now(START + 3 * DAY + NEXT) != {}
        # Nobody confirmed anything for two days.
        w.erp.down = True
        w.clock.set(START + 6 * DAY)
        assert await w.seen() == {}

    async with Shop() as w:
        # Sales gets no V3 requests, so ERP offers no task list. Their other work still arrives.
        await w.switch(lead_idle='on')
        w.erp.tools = w.erp.tools[1:]
        w.erp.give('101', 'lead_idle', *(row(number, label=f'Lead {number}') for number in range(1, 9)))
        await w.check()
        part = (await w.seen())['lead_idle']
        assert part['count'] == 8 and len(part['rows']) == 5 and await w.titles() == []
        # Bob uses the V3 login that Alice already has. He gets nothing of it, also without a task list.
        w.erp.employees['bob'] = '101'
        await w.check(START + NEXT)
        assert await w.items('bob') == {} and (await w.seen())['lead_idle']['count'] == 8
        w.erp.employees['bob'] = '102'
        # Without any source there is nothing they may read, as before.
        await w.switch(lead_idle='off')
        await w.check(START + 3 * NEXT)
        assert (await w.employee()).refused_at
        # They sign in to V3 as someone else. The old work goes at once.
        await w.switch(lead_idle='on')
        await w.check(START + 4 * NEXT)
        w.erp.employees['alice'] = '555'
        await w.sign_in(token=SIGNED_IN)
        await w.check(START + 5 * NEXT)
        assert await w.items() == {}


async def _check_brief():
    """Each item is mentioned once, and only when the message really arrived."""
    async with Shop() as w:
        await w.switch(invoice_overdue='on', lead_idle='on', quiet_customer='on', container_delayed='on', deal_late=['alice'])
        w.erp.give('101', 'invoice_overdue', row(1, customer='PT *Contoh*'), row(2), row(3), row(4))
        w.erp.give('101', 'lead_idle', *(row(number, label=f'Lead {number}') for number in range(10, 18)))
        w.erp.give('101', 'quiet_customer', row(20, label='', customer='PT Diam'))
        w.erp.give('101', 'deal_late', row(21, label='Masih diuji'))
        await w.check()
        first = await w.brief(posts=False)
        assert first == (
            'Yang baru di V3 untuk kamu:\n\n'
            '- Invoice lewat jatuh tempo (4): [INV-1 PT \\*Contoh\\*](https://work.wilopocargo.com/invoice/1/show) '
            'lewat 1-30 hari, jatuh tempo 2 Jan; [INV-2 PT Contoh](https://work.wilopocargo.com/invoice/2/show) '
            'lewat 1-30 hari, jatuh tempo 2 Jan; 2 lainnya\n'
            '- Lead belum ditindaklanjuti (5): [Lead 10](https://work.wilopocargo.com/lead/10/show) terakhir 2 Jan; '
            '[Lead 11](https://work.wilopocargo.com/lead/11/show) terakhir 2 Jan; 3 lainnya'
        ), first
        # It did not arrive, so the next one says the same. After that only the leads that were left are new.
        assert await w.brief() == first
        assert 'Lead belum ditindaklanjuti (3): [Lead 15]' in await w.brief() and await w.brief() is None
        # An invoice that moved to an older group is new again. One that comes back in the same group is not.
        w.erp.give('101', 'invoice_overdue', row(1, state='31-60'), row(2))
        await w.check(START + NEXT)
        assert 'Invoice lewat jatuh tempo (1): [INV-1 PT Contoh]' in await w.brief()
        w.erp.give('101', 'invoice_overdue')
        await w.check(START + 2 * NEXT)
        w.erp.give('101', 'invoice_overdue', row(2))
        await w.check(START + 3 * NEXT)
        assert await w.titles_of('invoice_overdue') == ['INV-2 PT Contoh'] and await w.brief() is None
        # Quiet customers come on Monday. Something urgent that nobody heard about comes any day.
        w.erp.give('101', 'container_delayed', row(30, label='TEMU1', state='Delay', count=1))
        await w.check(START + 4 * NEXT)
        assert 'Kontainer terlambat (1)' in await w.brief()
        await w.check(MONDAY)
        assert await w.brief() == (
            'Yang baru di V3 untuk kamu:\n\n- Customer sudah lama tidak kirim (1): '
            '[PT Diam](https://work.wilopocargo.com/customer/20/show) kiriman terakhir 2 Jan'
        )

    async with Shop() as w:
        # At most five sources in one message. The others come with the next one.
        names = ('invoice_overdue', 'invoice_due', 'deal_late', 'lead_idle', 'container_arrived', 'no_owner')
        await w.switch(**{name: 'on' for name in names})
        for number, name in enumerate(names):
            w.erp.give('101', name, row(number, label=f'Nomor {number}'))
        await w.check()
        text = await w.brief()
        assert text.count('\n- ') == 6 and text.endswith('- Yang lain ada di Aktivitas') and 'tanpa sales' not in text
        assert 'Customer tanpa sales aktif (1)' in await w.brief()

        # The real morning message: it stands below the V3 requests, and only that message marks them as told.
        from open_webui.models.chat_messages import ChatMessages
        from open_webui.models.chats import Chat, _wilo_chat_id
        from open_webui.utils import wilo

        w.erp.give('101', 'invoice_due', row(50, state='', date='2027-01-10'))
        w.erp.assign(9, '101', START, 'Permintaan V3')
        await w.check(START.replace(day=9, hour=7))
        chat_id = _wilo_chat_id('alice')

        async def morning(day, fails=False):
            w.clock.set(START.replace(day=day, hour=7, minute=30, second=5))
            before = set(await ChatMessages.get_messages_map_by_chat_id(chat_id))
            async with w.db() as db:
                (await db.get(Chat, chat_id)).wilo_next_brief_at = w.clock.time_ns() - NS
                await db.commit()
            claims = dict(await wilo.claim_due_wilo_briefs(w.clock.time_ns()))
            leaf = patch('open_webui.models.chats.Chats.append_wilo_message', AsyncMock(side_effect=ValueError))
            with patch.object(wilo, 'wilo_connections', return_value={}):
                if fails:
                    with leaf:
                        try:
                            await wilo.execute_wilo_brief(w.app, chat_id, claims[chat_id])
                        except ValueError:
                            pass
                else:
                    await wilo.execute_wilo_brief(w.app, chat_id, claims[chat_id])
            messages = await ChatMessages.get_messages_map_by_chat_id(chat_id)
            async with w.db() as db:
                assert 'telling' not in (await db.get(Chat, chat_id)).meta.get('wilo_activity', {})
            return [message['content'] for key, message in messages.items() if key not in before]

        assert await morning(9, fails=True) == []
        [text] = await morning(9)
        assert text.index('Permintaan V3') < text.index('Yang baru di V3 untuk kamu:') and 'INV-50 PT Contoh' in text
        await w.check(MONDAY.replace(hour=7))
        [text] = await morning(11)
        assert 'Permintaan V3' in text and 'Yang baru di V3' not in text


async def _check_verdicts():
    """The owner says what is wrong, and the admin reads how often next to the switch."""
    async with Shop() as w:
        await w.switch(invoice_overdue=['alice'], deal_late='on')
        w.erp.give('101', 'invoice_overdue', row(1), row(2), row(3))
        w.erp.give('101', 'deal_late', row(4, label='Budi'), row(5, label='Sari'))
        w.erp.assign(9, '101', START - DAY, 'Permintaan V3')
        await w.check()
        assert (await w.judge('INV-1 PT Contoh', 'right')).status_code == 200
        response = await w.judge('INV-2 PT Contoh', why='Sudah lunas kemarin')
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        [part, _] = response.json()['requests']['sources']
        assert [(item['title'], item['verdict']) for item in part['rows']] == [('INV-1 PT Contoh', 'right'), ('INV-3 PT Contoh', None)]
        # Outside a test there is only Salah.
        assert (await w.judge('Budi', 'right')).status_code == 409 and (await w.judge('Budi')).status_code == 200
        assert 'Sari' in await w.brief() and 'Budi' not in str(await w.seen())
        for title, about, code in (
            ('Sari', {'why': ' '}, 400), ('Sari', {'why': 'Kurang Rp 500.000'}, 400), ('Sari', {'verdict': 'hapus'}, 422),
            ('Sari', {'user': 'bob'}, 409), ('INV-2 PT Contoh', {}, 409), ('Permintaan V3', {}, 409), ('Sari', {'user': 'admin'}, 404),
        ):
            assert (await w.judge(title, **about)).status_code == code, (title, about)
        # It stays away while V3 keeps listing it, and what is closed cannot be judged.
        w.erp.give('101', 'deal_late', row(4, label='Budi'))
        await w.check(START + NEXT)
        assert 'deal_late' not in await w.seen() and (await w.judge('Sari')).status_code == 409
        report = {part['source']: part for part in (await w.request('GET', '/configs/wilo/sources', 'admin')).json()['sources']}
        assert [report['invoice_overdue'][key] for key in ('mode', 'testers', 'found', 'right', 'wrong', 'reasons')] == [
            'shadow', ['alice'], 3, 1, 1, ['Sudah lunas kemarin'],
        ]
        assert [report['deal_late'][key] for key in ('found', 'right', 'wrong', 'reasons')] == [2, 0, 1, ['Sudah lunas']]
        # A month later it starts from nothing.
        w.clock.set(START + 31 * DAY)
        report = {part['source']: part for part in (await w.request('GET', '/configs/wilo/sources', 'admin')).json()['sources']}
        assert report['deal_late']['found'] == report['deal_late']['wrong'] == 0
        # Two taps at once count once.
        await w.check(START + 32 * DAY)
        w.erp.give('101', 'deal_late', row(6, label='Tono'))
        await w.check(START + 32 * DAY + HOUR)
        assert sorted(answer.status_code for answer in await asyncio.gather(w.judge('Tono'), w.judge('Tono'))) == [200, 409]


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_check_switches, _check_notes, _check_checks, _check_brief, _check_verdicts):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-sources-') as directory:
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
