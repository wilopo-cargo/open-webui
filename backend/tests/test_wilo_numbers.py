"""Targets for a number in V3 or a sheet: what the leader confirms, who sees it, proposals for the company, and reading."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_blockers import EVERYONE, MONDAY, Floor  # noqa: E402
from test_wilo_work import CONNECTION, DAY, HOUR, MODEL, SIGNED_IN, START, WIB, Erp, migrated  # noqa: E402

YES, NO = 0, 1
SHEET = 'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz012345/edit#gid=0'
INVOICES = {'dataset': 'invoices', 'measure': 'invoice_outstanding_amount'}
# Friday 8 January 2027. Gita leads Finance with Carol, Fitri leads Operations, Dina leads Import Ops in it, and Eka
# leads the company.


def test_wilo_numbers():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Ledger(Erp):
    """Also the `query_dataset` contract of wilopo-service: one total of one measure."""

    def __init__(self):
        super().__init__()
        self.tools = [{'name': 'task_list'}, {'name': 'query_dataset'}]
        self.totals, self.unit, self.scope, self.error, self.asked = {}, 'IDR', 'all_customers', None, []

    async def call(self, user_id, name, args):
        if name != 'query_dataset':
            return await super().call(user_id, name, args)
        assert {'dataset', 'measures'} <= set(args) <= {'dataset', 'measures', 'filters', 'date_basis', 'date_range'}
        span = args.get('date_range')
        self.asked.append((user_id, span and (span['from'], span['to'])))
        if self.error:
            return {'isError': True, 'content': [{'type': 'text', 'text': self.error}]}
        return {'structuredContent': {
            'dataset': args['dataset'], 'scope': self.scope, 'total_groups': 1, 'truncated': False,
            'columns': [{'name': args['measures'][0], 'type': 'string', 'label': 'x', 'unit': self.unit}],
            # A sum of nothing is 0, and an average of nothing is empty.
            'rows': [[self.totals.get(span and span['from'], '0')]],
        }}


class Desk(Floor):
    """The same company. Every leader has ERP connected, and there is a sheet."""

    def __init__(self):
        super().__init__()
        self.erp = Ledger()
        self.erp.employees |= {'gita': '104', 'fitri': '105', 'eka': '106', 'dina': '107'}
        self.cells, self.grant = [['Rp 1.250.000']], {'access_token': 'fixture'}

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.models.oauth_sessions import OAuthSessions
        from open_webui.models.users import Users
        from open_webui.utils import wilo_numbers

        self.numbers = wilo_numbers
        for user in ('carol', 'dina', 'eka', 'fitri', 'gita'):
            await OAuthSessions.create_session(user, 'mcp:erp', SIGNED_IN)

        async def eligible(_user, _model, toolkits):
            return {name: CONNECTION for name in toolkits if name != self.missing}

        async def owner(_request, user_id):
            model = self.grants.get(user_id)
            return (await Users.get_user_by_id(user_id), model) if model else (None, None)

        async def read(grant, toolkit, arguments):
            assert grant == {'access_token': 'fixture'} and toolkit == 'googlesheets'
            assert set(arguments) == {'spreadsheetId', 'range'}
            self.ranges.append(arguments)
            if self.cells is None:
                raise ValueError('closed')
            return {'range': arguments['range'], 'values': self.cells}

        self.missing, self.ranges = None, []
        for name, value in (
            ('datetime', self.clock.datetime()), ('time', self.clock.time), ('_eligible_servers', eligible),
            ('_owner_model', owner), ('_read', read), ('_resolve_grant', AsyncMock(side_effect=lambda *_: self.grant)),
        ):
            self.patches.enter_context(patch.object(wilo_numbers, name, value))
        return self

    async def target(self, user, method='set', name='Belum dibayar', *, answer=YES, ask=True, **values):
        """Call the tool as Wilo's chat does. Returns its answer and the card the leader saw."""
        cards = []

        async def tap(event):
            cards.extend(event['data']['questions'])
            if callable(answer):
                return await answer() or {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': YES}}}
            return {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': answer}}}

        if method == 'set':
            values = {'goal': 1_000_000_000, 'better': 'lower', **({} if 'sheet' in values else INVOICES), **values}
        with patch('open_webui.utils.models.get_available_wilo_model', AsyncMock(return_value=self.grants.get(user))):
            result = await self.numbers.manage_number_target(
                method, name, **values, __user__={'id': user}, __event_call__=tap if ask else None
            )
        assert self.erp.open_clients == 0
        return json.loads(result), cards[0] if cards else None

    async def shown(self, user):
        """What this person sees, by name."""
        response = await self.request('GET', '/chats/wilo/activity?teams=true', user)
        return {row['name']: row for row in response.json().get('numbers', [])}

    async def seen_by(self, name):
        return {user for user in EVERYONE if name in await self.shown(user)}

    async def saved(self):
        from open_webui.models.wilo import WiloNumber
        from sqlalchemy import select

        async with self.db() as db:
            return list(await db.scalars(select(WiloNumber).order_by(WiloNumber.starts_on, WiloNumber.set_at)))

    async def decide(self, user, name, answer='confirmed'):
        [row] = [row for row in await self.saved() if row.name == name and not row.confirmed_by]
        return (await self.request('POST', f'/chats/wilo/numbers/{row.id}', user, json={'answer': answer})).status_code

    async def read(self, at=None):
        """Run the scheduler at this moment. Returns what was asked in V3."""
        if at:
            self.clock.set(at)
        self.erp.asked.clear()
        self.ranges.clear()
        await self.numbers.read_due_numbers(self.app)
        assert self.erp.open_clients == 0
        return self.erp.asked


def _migration_check():
    from open_webui.models.wilo import WiloNumber, WiloTarget

    with migrated(WiloNumber, WiloTarget):
        pass


def _check_cells():
    """What a cell means, and how a number is written. A wrong guess about 1.250 would be a thousand times off."""
    from open_webui.utils.wilo_numbers import _CELL, _SHEET, NumberError, cell_number, shown

    for text, comma, value, style in (
        ('Rp 1.250.000', None, '1250000', True), ('1,250,000', None, '1250000', False), ('Rp1.250.000,50', None, '1250000.50', True),
        ('32,5%', None, '32.5', True), ('32.5 %', None, '32.5', False), ('1250', None, '1250', None), ('1250', False, '1250', False),
        ('Rp 1.250.000 IDR', None, '1250000', True), ('1.250.000 rupiah', None, '1250000', True),
        ('1.250', True, '1250', True), ('1.250', False, '1.250', False), ('1,250', False, '1250', False), ('-5', None, '-5', None),
        ('(1.250.000)', None, '-1250000', True), ('Rp -20.000.000', None, '-20000000', True), ('120 unit', None, '120', None),
        ('IDR 5', None, '5', None), ('12,5 m3', None, '12.5', True), (' 0 ', None, '0', None), ('1,234.5', True, '1234.5', False),
    ):
        assert cell_number(text, comma)[:2] == (Decimal(value), style), text
    for text, after in (('32,5%', '%'), ('12,5 M3', 'm3'), ('120 Unit', 'unit'), ('Rp 5', '')):
        assert cell_number(text, None)[2] == after, text
    for text, problem in (
        ('1.250', 'ambiguous'), ('1,250', 'ambiguous'), ('Q4 2026', 'number'), ('', 'number'), ('Belum ada', 'number'),
        ('#REF!', 'number'), ('1.25.000', 'number'), ('12/2026', 'number'), ('5 dari 7', 'number'), ('1.25E+09', 'number'),
        ('Rp 1,2 M', 'number'), ('12 juta', 'number'), ('3,5jt', 'number'), ('40K', 'number'), ('1,25 mln', 'number'),
        ('1,25 mil', 'number'), ('3 mlr', 'number'), ('2 bio', 'number'), ('5 ribuan', 'number'), ('Rp 1,25 xyz', 'number'),
        ('IDR 40%', 'number'),
    ):
        try:
            cell_number(text, None)
        except NumberError as error:
            assert error.problem == problem, text
        else:
            raise AssertionError(text)
    for value, unit, text in (
        ('1250000.5', 'IDR', 'Rp 1.250.000,5'), ('32.50', '%', '32,5%'), ('0', '', '0'), ('-1500', 'IDR', 'Rp -1.500'),
        ('12.345', 'CBM', '12,34 CBM'), ('9007199254740993', 'IDR', 'Rp 9.007.199.254.740.993'),
    ):
        assert shown(value, unit) == text, value
    for cell, valid in (
        ('Ringkasan!B4', True), ("'Laba Rugi'!$C$2:C", True), ('Data!C2:C40', True), ('B4', False), ('C2:C', False), ('!B4', False),
        ('Data!B0', False), ('Ringkasan', False), ('Data!B4:', False), ('', False), ('A1!', False), ('=SUM(A1)', False),
    ):
        assert bool(_CELL.fullmatch(cell)) is valid, cell
    assert _SHEET.fullmatch(SHEET)[1] == '1AbCdEfGhIjKlMnOpQrStUvWxYz012345'
    for link in ('https://docs.google.com.jahat.test/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz', 'https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz', 'abc'):
        assert not _SHEET.fullmatch(link), link


async def _check_connection():
    """Only Google's own server, its one read tool and the read-only scope. A sheet is no source for a brief."""
    from open_webui.utils import wilo

    scope = 'openid email https://www.googleapis.com/auth/spreadsheets.readonly'
    config = {'enable': True, 'function_name_filter_list': 'get_values'}
    good = {
        'type': 'mcp', 'url': 'https://sheetsmcp.googleapis.com/mcp/v1self', 'auth_type': 'oauth_2.1_static',
        'info': {'id': 'sheets', 'oauth_scope': scope}, 'config': config,
    }
    model = {'info': {'meta': {'toolIds': ['server:mcp:sheets']}}}

    async def found(**changes):
        with (
            patch.object(wilo.Config, 'get', AsyncMock(return_value=[{**good, **changes}])),
            patch.object(wilo, 'has_connection_access', AsyncMock(return_value=True)),
        ):
            return [*await wilo._eligible_servers(None, model, ('googlesheets',)), *await wilo._eligible_servers(None, model)]

    assert await found() == ['googlesheets']
    for changes in (
        {'url': 'https://sheetsmcp.googleapis.com/mcp/v1'}, {'url': f'{good["url"]}?x=1'}, {'url': 'https://jahat.test/mcp/v1self'},
        {'config': {**config, 'function_name_filter_list': 'get_values,update_values'}}, {'config': {**config, 'function_name_filter_list': ''}},
        {'config': {**config, 'enable': False}}, {'info': {'id': 'sheets', 'oauth_scope': scope.removesuffix('.readonly')}},
        {'info': {'id': 'sheets', 'oauth_scope': f'{scope} https://www.googleapis.com/auth/drive.readonly'}}, {'auth_type': 'none'},
    ):
        assert await found(**changes) == [], changes
    # Connecting a sheet starts no brief about email.
    for sources, queued in (({'googlesheets': {'access_token': 'x'}}, None), ({'googlesheets': {'access_token': 'x'}, 'gmail': {'access_token': 'x'}}, ['gmail'])):
        with (
            patch.object(wilo, 'interactive_connections', AsyncMock(return_value=sources)),
            patch.object(wilo, '_queue_first_brief', AsyncMock()) as queue,
        ):
            actions, states = await wilo.wilo_actions(None, SimpleNamespace(id='u'), model, queue_first=True)
            assert actions == [] and states == dict.fromkeys(sources, 'connected')
        assert (queue.await_args and queue.await_args.args[1]) == queued


async def _check_set():
    """A leader confirms a number that was read as them. The team and the leaders above see it."""
    async with Desk() as w:
        w.erp.totals = {'2027-01-01': '1250000000', '2026-12-01': '1400000000.50'}
        result, card = await w.target('gita', filters=[{'field': 'aging_bucket', 'values': ['overdue_61_90', 'overdue_91_plus']}])
        assert result == {'saved': True, 'waits_for_approval': False, 'starts_on': '2027-01-08'}
        assert (card['header'], card['question']) == (
            'Target tim Finance',
            'Belum dibayar: maksimal Rp 1.000.000.000, dihitung per bulan. '
            'Angkanya Rp 1.250.000.000 sejauh ini di bulan Jan, dan Rp 1.400.000.000,5 di bulan Des. '
            'Sumbernya V3, invoices, invoice_outstanding_amount (aging_bucket: overdue_61_90, overdue_91_plus), '
            'dibaca dengan akses kamu. Semua orang di tim Finance dan pimpinan di atasnya melihat angkanya.',
        )
        assert w.erp.asked == [('gita', ('2027-01-01', '2027-01-31')), ('gita', ('2026-12-01', '2026-12-31'))]
        assert await w.seen_by('Belum dibayar') == {'gita', 'carol', 'eka'}
        row = (await w.shown('carol'))['Belum dibayar']
        assert (row['now'], row['goal'], row['reached'], row['before'], row['set_by'], row['partial']) == (
            'Rp 1.250.000.000 sejauh ini di bulan Jan', 'maksimal Rp 1.000.000.000', False,
            'Rp 1.400.000.000,5 di bulan Des', 'Gita', False,
        )
        # Exactly the goal is good enough, on both sides.
        for value, better, reached in (('1000', 'lower', True), ('1000.01', 'lower', False), ('1000', 'higher', True), ('999.99', 'higher', False)):
            w.erp.totals = {'2027-01-01': value}
            assert (await w.target('dina', name=f'{better} {value}', goal=1000, better=better))[0]['saved']
            assert (await w.shown('dina'))[f'{better} {value}']['reached'] is reached, (value, better)
        # The team hears that there is a target, without the numbers.
        assert await w.inbox('carol') == ['Gita menetapkan target tim Finance “Belum dibayar”. Angkanya ada di Aktivitas Wilo.']
        assert [await w.inbox(user) for user in ('gita', 'eka')] == [[]] * 2

        # What stops it before there is a card.
        for user, values, error in (
            ('alice', {}, 'does not lead a team'), ('carol', {}, 'does not lead a team'), ('admin', {}, 'does not lead a team'),
            ('gita', {'team': 'Operations'}, 'They lead: Finance'), ('fitri', {'team': 'Finance'}, 'They lead: Operations, Import Ops'),
            ('gita', {'goal': None}, 'Ask for the number'), ('gita', {'goal': float('inf')}, 'Ask for the number'),
            ('gita', {'goal': True}, 'Ask for the number'), ('gita', {'better': None}, 'whether higher or lower'),
            ('gita', {'period': 'year'}, 'week or month'), ('gita', {'name': 'x' * 61}, 'shorter name'),
            ('gita', {'name': ' '}, 'Tulis dulu nama'), ('gita', {'name': 'Kurang Rp 500.000'}, 'nominal uang'),
            ('gita', {'ends_on': '2027-01-07'}, 'last day'), ('gita', {'ends_on': 'besok'}, 'last day'), ('gita', {'ends_on': '20270107'}, 'last day'),
            ('gita', {'sheet': SHEET, 'cell': 'B4', **INVOICES}, 'either a V3 dataset'), ('gita', {'dataset': ''}, 'either a V3 dataset'),
            ('gita', {'measure': ''}, 'query_metadata'), ('gita', {'filters': [{'field': 'x', 'values': []}]}, 'query_metadata'),
            ('gita', {'filters': ['x']}, 'query_metadata'), ('gita', {'helps': 'Laba'}, 'There are: none'), ('gita', {'ask': False}, 'browser'),
        ):
            result, card = await w.target(user, **{'name': 'Lain', **values})
            assert card is None and error in result['error'], (values, result)
        w.erp.asked.clear()
        for change, error in (
            ({'error': 'not permitted'}, 'does not let this person'), ({'error': 'invalid parameters'}, 'query_metadata'),
            ({'error': 'unavailable'}, 'ERP could not be read now'),
            ({'tools': [{'name': 'task_list'}]}, 'does not let this person'), ({'refused': PermissionError()}, 'went wrong'),
        ):
            before = {name: getattr(w.erp, name) for name in change}
            for name, value in change.items():
                setattr(w.erp, name, value)
            result, card = await w.target('gita', name='Lain')
            assert card is None and error in result['error'], change
            for name, value in before.items():
                setattr(w.erp, name, value)
        w.missing = 'erp'
        assert 'has to be connected' in (await w.target('gita', name='Lain'))[0]['error']
        w.missing = None
        for answer in (NO, 2):
            assert (await w.target('gita', name='Lain', answer=answer))[0]['saved'] is False

        # What happens while the card is open.
        async def lost():
            await w.set_role('fin', 'gita', 'member')

        async def first():
            assert (await w.target('eka', team='Finance', name='lain'))[0]['saved']

        assert 'Something changed' in (await w.target('gita', name='Lain', answer=lost))[0]['reason']
        await w.set_role('fin', 'gita', 'owner')
        assert 'Something changed' in (await w.target('gita', name='Lain', answer=first))[0]['reason']
        assert sorted(row.name for row in await w.saved() if row.team_id == 'fin') == ['Belum dibayar', 'lain']

        # V3 counts only their own customers, and nothing at all is zero.
        w.erp.scope, w.erp.totals, w.erp.unit = 'assigned_customers', {}, ''
        result, card = await w.target('dina', name='Kiriman', goal=20, better='higher', period='week')
        assert result['saved'] and 'V3 hanya menghitung pelanggan yang ditugaskan ke kamu.' in card['question']
        assert 'Angkanya 0 sejauh ini minggu ini, dan 0 di minggu 28 Des.' in card['question']
        assert await w.seen_by('Kiriman') == {'dina', 'alice', 'bob', 'fitri', 'eka'}
        assert (await w.shown('alice'))['Kiriman']['partial'] is True
        # An average of nothing is no number. Zero days would look like a target that was reached.
        w.erp.totals, w.erp.unit = {'2027-01-01': None, '2026-12-01': '12.5'}, 'hari'
        result, card = await w.target('dina', name='Lama kirim', goal=10)
        assert result['saved'] and 'Belum ada angkanya di bulan Jan, dan 12,5 hari di bulan Des.' in card['question']
        row = (await w.shown('dina'))['Lama kirim']
        assert (row['now'], row['reached'], row['before']) == (None, None, '12,5 hari di bulan Des')
        w.erp.totals = {'2027-01-01': None, '2026-12-01': None}
        assert 'query_metadata' in (await w.target('dina', name='Lama sekali', goal=10))[0]['error']
        # The day can be written in another way, and it is saved in one.
        w.erp.totals = {}
        assert (await w.target('dina', name='Sampai', goal=10, ends_on='20270120'))[0]['saved']
        assert (await w.shown('dina'))['Sampai']['ends_on'] == '2027-01-20'

        # Someone outside the company, or after targets were switched off, sees nothing.
        from open_webui.models.config import Config

        assert await w.shown('admin') == {}
        await Config.upsert({'wilo.team': ''})
        assert await w.shown('gita') == {} and await w.read() == []


async def _check_versions():
    """A change waits for the next month, so a running number keeps its goal. A stop counts today."""
    async with Desk() as w:
        w.erp.totals = {'2027-01-01': '900'}
        assert (await w.target('gita', goal=1000))[0]['starts_on'] == '2027-01-08'
        result, card = await w.target('gita', name='belum DIBAYAR', goal=800)
        assert result['starts_on'] == '2027-02-01'
        assert 'Sekarang targetnya maksimal Rp 1.000. Yang baru mulai 1 Feb.' in card['question']
        # A second change takes the place of the first one, which never started.
        assert (await w.target('gita', name='Belum dibayar', goal=700))[0]['starts_on'] == '2027-02-01'
        assert [(row.goal, row.starts_on, row.ends_on) for row in await w.saved()] == [
            ('1000', '2027-01-08', '2027-01-31'), ('700', '2027-02-01', None),
        ]
        response = await w.request('GET', '/chats/wilo/activity?teams=true', 'carol')
        assert [(row['goal'], row['starts_on']) for row in response.json()['numbers']] == [
            ('maksimal Rp 1.000', None), ('maksimal Rp 700', '2027-02-01'),
        ]
        # In February the new one counts, and the old one is gone a week later.
        w.clock.set(datetime(2027, 2, 9, 9, tzinfo=WIB))
        assert (await w.shown('carol'))['Belum dibayar']['goal'] == 'maksimal Rp 700'
        assert len((await w.request('GET', '/chats/wilo/activity?teams=true', 'carol')).json()['numbers']) == 1
        assert (await w.target('gita', 'set', goal=600))[0]['starts_on'] == '2027-03-01'
        # Stopping ends what runs, and what was still to come.
        assert 'There are' not in str((await w.target('gita', 'stop', name='Tidak ada'))[0])
        assert 'This team has: Belum dibayar' in (await w.target('gita', 'stop', name=''))[0]['error']
        assert (await w.target('gita', 'stop', answer=NO))[0]['saved'] is False
        result, card = await w.target('gita', 'stop')
        assert result == {'saved': True} and card['question'] == 'Target “Belum dibayar” tim Finance berhenti hari ini.'
        assert [(row.goal, row.ends_on) for row in await w.saved()] == [('1000', '2027-01-31'), ('700', '2027-02-09')]
        w.clock.set(w.clock.now + 8 * DAY)
        assert await w.shown('gita') == {}

    async with Desk() as w:
        # A target that was stopped stays stopped. The same name can run again from tomorrow.
        w.erp.totals = {'2027-01-01': '900'}
        assert (await w.target('gita', goal=1000))[0]['saved']
        await w.set_role('fin', 'carol', 'owner')

        async def stopped():
            assert (await w.target('carol', 'stop'))[0] == {'saved': True}

        assert 'Something changed' in (await w.target('gita', goal=800, answer=stopped))[0]['reason']
        assert [(row.goal, row.ends_on) for row in await w.saved()] == [('1000', '2027-01-08')]
        assert (await w.target('gita', goal=800))[0]['starts_on'] == '2027-01-09'
        # One with an end keeps it, and the next one follows the day after.
        assert (await w.target('gita', name='Kas', goal=5, ends_on='2027-01-20'))[0]['saved']
        assert (await w.target('gita', name='Kas', goal=6))[0]['starts_on'] == '2027-01-21'
        assert [(row.goal, row.ends_on) for row in await w.saved()] == [
            ('1000', '2027-01-08'), ('5', '2027-01-20'), ('800', None), ('6', None),
        ]
        # Two leaders save one new name at the same moment. One of them has to look again.
        both = [w.target(user, name='Baru', goal=1) for user in ('gita', 'carol')]
        assert sorted(result['saved'] for result, _ in await asyncio.gather(*both)) == [False, True]


async def _check_company():
    """The head of a division proposes a company target, and a leader of the company decides about it."""
    async with Desk() as w:
        w.erp.totals = {'2027-01-01': '500', '2026-12-01': '900'}
        laba = {'name': 'Laba kotor', 'team': 'contoh group', 'goal': 1000, 'better': 'higher'}
        result, card = await w.target('gita', **laba)
        assert result == {'saved': True, 'waits_for_approval': True, 'starts_on': '2027-01-08'}
        assert card['header'] == 'Target perusahaan' and card['question'].endswith('Semua kepala divisi melihat angkanya.')
        assert card['options'][0]['description'] == 'Jadi usulan, dan berlaku setelah disetujui Eka.'
        # Until then only the two of them see it. The brief tells Eka.
        assert await w.seen_by('Laba kotor') == {'gita', 'eka'}
        assert await w.inbox('eka') == ['Gita mengusulkan target perusahaan “Laba kotor”. Setujui atau tolak di Aktivitas Wilo.']
        assert 'Ada 1 usulan target perusahaan yang menunggu persetujuanmu di Aktivitas.' in await w.line(user='eka')
        assert 'usulan' not in (await w.line(user='gita') or '') and 'usulan' not in (await w.line(user='fitri') or '')
        assert (await w.shown('eka'))['Laba kotor']['may_confirm'] and not (await w.shown('gita'))['Laba kotor']['may_confirm']
        for user in ('gita', 'fitri', 'alice', 'admin'):
            assert await w.decide(user, 'Laba kotor') in (404, 409), user
        assert await w.decide('fitri', 'Laba kotor', 'rejected') == 409
        assert await w.read(MONDAY.replace(hour=8)) == []
        # A corrected proposal takes the place of the first one, and she can take it back.
        assert (await w.target('gita', **{**laba, 'goal': 1200}))[0]['saved']
        assert [row.goal for row in await w.saved()] == ['1200']
        assert await w.decide('gita', 'Laba kotor', 'rejected') == 200 and await w.saved() == []

        assert (await w.target('gita', **laba))[0]['saved']
        answers = await asyncio.gather(w.decide('eka', 'Laba kotor'), w.decide('eka', 'Laba kotor', 'rejected'))
        assert sorted(answers) == [200, 409]
        if not (rows := await w.saved()):  # Either tap can be first. The rest is about an approved one.
            assert (await w.target('gita', **laba))[0]['saved'] and await w.decide('eka', 'Laba kotor') == 200
            rows = await w.saved()
        assert [(row.set_by, row.confirmed_by) for row in rows] == [('gita', 'eka')]
        # Heads see the number. Staff do not, also in Finance.
        assert await w.seen_by('Laba kotor') == {'gita', 'fitri', 'eka'}
        assert (await w.inbox('fitri'))[-1] == (await w.inbox('gita'))[-1] == (
            'Eka menetapkan target perusahaan “Laba kotor”. Angkanya ada di Aktivitas Wilo.'
        )
        # Only leaders of the company change it from now on. Her next proposal waits again.
        for method in ('stop', 'link'):
            assert 'Only a leader of the company' in (await w.target('gita', method, 'Laba kotor', team='Contoh Group'))[0]['error']
        assert (await w.target('gita', **{**laba, 'goal': 1500}))[0]['waits_for_approval']
        assert await w.decide('eka', 'Laba kotor') == 200
        assert [(row.goal, row.starts_on, row.ends_on) for row in await w.saved()] == [
            ('1000', rows[0].starts_on, '2027-01-31'), ('1500', '2027-02-01', None),
        ]
        # The card names the goal that runs now, also when an older proposal was approved after it.
        assert (await w.target('gita', **{**laba, 'name': 'Stok', 'goal': 5}))[0]['saved']
        w.clock.set(w.clock.now + HOUR)
        assert (await w.target('eka', **{**laba, 'name': 'Stok', 'goal': 9}))[0]['saved'] and await w.decide('eka', 'Stok') == 200
        result, card = await w.target('eka', **{**laba, 'name': 'Stok', 'goal': 7}, answer=NO)
        assert 'Sekarang targetnya minimal Rp 9. Yang baru mulai 1 Feb.' in card['question']
        # Eka sets one herself, without a proposal. Leaders below a division cannot propose at all.
        assert (await w.target('eka', **{**laba, 'name': 'Kas'}))[0] == {
            'saved': True, 'waits_for_approval': False, 'starts_on': '2027-01-11',
        }
        assert 'They lead: Import Ops' in (await w.target('dina', **laba))[0]['error']
        # Without a leader of the company nobody could approve it.
        await w.set_role('co', 'eka', 'member')
        assert 'Nobody leads the company' in (await w.target('gita', **{**laba, 'name': 'Omzet'}))[0]['error']

    async with Desk() as w:
        # A proposal that would end before it can start is refused. What runs now goes on.
        w.erp.totals = {'2027-01-01': '500'}
        assert (await w.target('eka', **laba))[0]['saved']
        assert '2027-02-01 or later' in (await w.target('gita', **laba, ends_on='2027-01-31'))[0]['error']
        assert (await w.target('gita', **{**laba, 'goal': 1500, 'ends_on': '2027-02-10'}))[0]['saved']
        [_, waiting] = await w.saved()
        w.clock.set(datetime(2027, 2, 11, 9, tzinfo=WIB))
        response = await w.request('POST', f'/chats/wilo/numbers/{waiting.id}', 'eka', json={'answer': 'confirmed'})
        assert response.status_code == 409 and 'berakhir sebelum bisa mulai' in response.json()['detail']
        assert [(row.goal, row.ends_on, row.confirmed_by) for row in await w.saved()] == [
            ('1000', None, 'eka'), ('1500', '2027-02-10', None),
        ]
        assert await w.decide('eka', 'Laba kotor', 'rejected') == 200
        # A correction can have other capital letters. Two heads can propose the same name, and one approval counts at a time.
        for name in ('Omzet', 'OMZET'):
            assert (await w.target('gita', **{**laba, 'name': name}))[0]['saved']
        assert (await w.target('fitri', **{**laba, 'name': 'Omzet', 'goal': 7}))[0]['saved']
        assert [(row.name, row.set_by) for row in await w.saved() if not row.confirmed_by] == [('OMZET', 'gita'), ('Omzet', 'fitri')]
        assert await asyncio.gather(w.decide('eka', 'OMZET'), w.decide('eka', 'Omzet')) == [200, 200]
        assert sorted((row.starts_on, row.ends_on) for row in await w.saved() if row.name.casefold() == 'omzet') == [
            ('2027-02-11', '2027-02-28'), ('2027-03-01', None),
        ]
        # Someone who no longer heads a division could not read it, so there is nothing to approve.
        assert (await w.target('fitri', **{**laba, 'name': 'Kas'}))[0]['saved']
        await w.set_role('ops', 'fitri', 'member')
        assert await w.decide('eka', 'Kas') == 409 and await w.decide('eka', 'Kas', 'rejected') == 200


async def _check_links():
    """A team's target helps a company target. Heads see both, and staff see which one theirs helps."""
    async with Desk() as w:
        w.erp.totals = {'2027-01-01': '500'}
        assert (await w.target('eka', name='Laba kotor', goal=1000, better='higher'))[0]['saved']
        assert (await w.target('gita', helps='laba kotor'))[0]['saved']
        # Another head sees a number that helps the company. The card had said so.
        assert await w.seen_by('Belum dibayar') == {'gita', 'carol', 'eka', 'fitri'}
        assert (await w.shown('fitri'))['Laba kotor']['helped_by'] == ['Finance: Belum dibayar Rp 500 (maksimal Rp 1.000.000.000)']
        assert (await w.shown('carol'))['Belum dibayar']['helps'] == 'Laba kotor' and 'Laba kotor' not in await w.shown('carol')

        assert 'no on-time target' in (await w.target('fitri', 'link', '', team='Operations', helps='Laba kotor'))[0]['error']
        assert (await w.tool('fitri', team='Operations', due_days=0, goal=90))[0]['saved']
        assert (await w.tool('gita', due_days=0, goal=90))[0]['saved']
        assert 'There are: Laba kotor' in (await w.target('fitri', 'link', '', team='Operations', helps='Omzet'))[0]['error']
        result, card = await w.target('fitri', 'link', '', team='Operations', helps='Laba kotor')
        assert result == {'saved': True} and card['question'] == (
            'Target tepat waktu tim Operations membantu target perusahaan “Laba kotor”. Semua kepala divisi melihat angkanya.'
        )
        # Only for Operations. The on-time target of Finance helps nothing.
        assert (await w.shown('gita'))['Laba kotor']['helped_by'][1:] == ['Operations: belum ada yang jatuh tempo']
        w.erp.assign(1, '101', START, 'Hari ini')
        w.erp.assign(2, '102', START, 'Terlambat')
        w.erp.close(1, START + HOUR)
        await w.check()
        await w.check(MONDAY)
        assert (await w.shown('gita'))['Laba kotor']['helped_by'][1] == 'Operations: belum ada yang jatuh tempo'
        # Alice sees what her score is for, and not the company's number.
        assert (await w.activity('alice'))['target']['helps'] == 'Laba kotor' and await w.shown('alice') == {}
        # A change of the team's own target keeps the link, and so does a change of the company target.
        assert (await w.tool('fitri', team='Operations', due_days=1, goal=95))[0]['saved']
        assert (await w.target('eka', name='Laba kotor', goal=2000, better='higher'))[0]['starts_on'] == '2027-02-01'
        w.clock.set(datetime(2027, 2, 2, 9, tzinfo=WIB))
        rows = await w.shown('fitri')
        assert rows['Laba kotor']['goal'] == 'minimal Rp 2.000' and len(rows['Laba kotor']['helped_by']) == 2
        # Taken away again.
        result, card = await w.target('fitri', 'link', '', team='Operations')
        assert result == {'saved': True} and 'tidak lagi membantu' in card['question']
        assert (await w.target('gita', 'link'))[0] == {'saved': True}
        assert (await w.shown('eka'))['Laba kotor']['helped_by'] == []
        assert await w.seen_by('Belum dibayar') == {'gita', 'carol', 'eka'}

        # A new goal keeps the link. When the company target stops, the other heads no longer read what helped it.
        assert (await w.target('gita', 'link', helps='Laba kotor'))[0] == {'saved': True}
        result, card = await w.target('gita', goal=900)
        assert result['saved'] and card['question'].endswith(
            'Membantu target perusahaan “Laba kotor”. '
            'Semua orang di tim Finance, pimpinan di atasnya dan semua kepala divisi melihat angkanya.'
        )
        w.clock.set(datetime(2027, 3, 2, 9, tzinfo=WIB))
        assert (await w.shown('carol'))['Belum dibayar']['helps'] == 'Laba kotor' and 'Belum dibayar' in await w.shown('fitri')
        assert (await w.target('eka', 'stop', 'Laba kotor'))[0] == {'saved': True}
        w.clock.set(datetime(2027, 3, 3, 9, tzinfo=WIB))
        assert await w.seen_by('Belum dibayar') == {'gita', 'carol', 'eka'}

        # The model reads the same things in one place.
        with patch('open_webui.utils.models.get_available_wilo_model', AsyncMock(return_value=MODEL)):
            view = json.loads(await w.targets.manage_target('view', __user__={'id': 'gita'}))
        assert [row['name'] for row in view['number_targets']] == ['Laba kotor', 'Belum dibayar']


async def _check_reading():
    """Read a few times a day as the person who set it up. What cannot be read keeps its last number and says why."""
    from open_webui.models.oauth_sessions import OAuthSessions
    from open_webui.utils.mcp.client import MCPConnectionHTTPError

    async with Desk() as w:
        w.erp.totals = {'2027-01-01': '900', '2026-12-01': '400'}
        assert (await w.target('gita', goal=1000))[0]['saved']
        assert await w.read(START + HOUR) == []
        # After three hours, and in the first week of a month also the month before.
        w.erp.totals = {'2027-01-01': '1100', '2026-12-01': '450'}
        assert await w.read(START + 3 * HOUR) == [('gita', ('2027-01-01', '2027-01-31'))] + [
            ('gita', ('2026-12-01', '2026-12-31'))
        ] * (START.day <= 7)
        row = (await w.shown('gita'))['Belum dibayar']
        assert (row['now'], row['reached']) == ('Rp 1.100 sejauh ini di bulan Jan', False)
        assert row['read_at'] == int((START + 3 * HOUR).timestamp())
        assert await w.read(MONDAY.replace(day=10, hour=9)) == [] == await w.read(MONDAY.replace(hour=6)) == await w.read(MONDAY.replace(hour=18))
        w.erp.totals = {'2027-02-01': '5', '2027-01-01': '1200'}
        assert await w.read(datetime(2027, 2, 3, 7, tzinfo=WIB)) == [
            ('gita', ('2027-02-01', '2027-02-28')), ('gita', ('2027-01-01', '2027-01-31')),
        ]
        row = (await w.shown('gita'))['Belum dibayar']
        assert (row['now'], row['before']) == ('Rp 5 sejauh ini di bulan Feb', 'Rp 1.200 di bulan Jan')
        # Two servers start together. One of them reads it.
        w.clock.set(w.clock.now + 3 * HOUR)
        [saved] = await w.saved()
        assert sorted(await asyncio.gather(w.numbers._claim(saved.id), w.numbers._claim(saved.id))) == [False, True]

        async def problem(at):
            await w.read(at)
            row = (await w.shown('carol'))['Belum dibayar']
            assert row['now'] == 'Rp 5 sejauh ini di bulan Feb'
            return row['problem']

        now = datetime(2027, 2, 4, 9, tzinfo=WIB)
        w.erp.down = True
        assert await problem(now) == 'ERP belum bisa dibaca.'
        assert await w.read(now + HOUR / 4) == []
        await OAuthSessions.update_session_by_id(
            (await OAuthSessions.get_session_by_provider_and_user_id('mcp:erp', 'gita')).id, {}
        )
        assert await problem(now + HOUR / 2) == 'Gita perlu menyambungkan ERP lagi di chat Wilo.'
        w.erp.down = False
        await w.sign_in('gita', token=SIGNED_IN)
        w.erp.refused = MCPConnectionHTTPError(403)
        assert 'sudah tidak bisa membaca' in await problem(now + HOUR)
        w.erp.refused = None
        for change, expected in (
            ({'error': 'not permitted'}, 'sudah tidak bisa membaca'), ({'unit': 'CBM'}, 'tidak berisi satu angka lagi'),
            ({'error': 'unavailable'}, 'ERP belum bisa dibaca.'),
        ):
            for name, value in change.items():
                setattr(w.erp, name, value)
            now += HOUR
            assert expected in await problem(now + HOUR), change
            w.erp.error, w.erp.unit = None, 'IDR'
        # She lost access to Wilo, then no longer leads Finance.
        grant, w.grants['gita'] = w.grants['gita'], None
        assert 'sudah tidak bisa membaca' in await problem(now + 2 * HOUR)
        w.grants['gita'] = grant
        await w.set_role('fin', 'gita', 'member')
        w.erp.asked.clear()
        assert 'sudah tidak bisa membaca' in await problem(now + 3 * HOUR) and w.erp.asked == []
        await w.set_role('fin', 'gita', 'owner')
        # It works again, and the problem is gone.
        assert await w.read(now + 4 * HOUR) and (await w.shown('carol'))['Belum dibayar']['problem'] is None
        # While she pauses Wilo, nothing is read with her access. The last number stays, however old.
        assert (await w.request('POST', '/chats/wilo/brief', 'gita', json={'enabled': False})).status_code == 200
        assert await w.read(datetime(2027, 2, 6, 9, tzinfo=WIB)) == []
        assert (await w.shown('carol'))['Belum dibayar']['problem'] == 'Wilo Gita sedang dijeda, jadi angka ini tidak dibaca.'
        w.clock.set(datetime(2027, 5, 11, 9, tzinfo=WIB))
        row = (await w.shown('carol'))['Belum dibayar']
        assert (row['now'], row['before']) == (None, 'Rp 5 di bulan Feb')

    async with Desk() as w:
        # Nobody could read it from 20 January until 10 February. January closed meanwhile, so it is read again.
        w.erp.totals = {'2027-01-01': '500'}
        assert (await w.target('gita', goal=1000))[0]['saved']
        await w.read(datetime(2027, 1, 20, 9, tzinfo=WIB))
        w.erp.totals = {'2027-01-01': '1900', '2027-02-01': '3'}
        w.erp.down = True
        await w.read(datetime(2027, 2, 9, 9, tzinfo=WIB))
        w.erp.down = False
        assert await w.read(datetime(2027, 2, 10, 9, tzinfo=WIB)) == [
            ('gita', ('2027-02-01', '2027-02-28')), ('gita', ('2027-01-01', '2027-01-31')),
        ]
        assert (await w.shown('gita'))['Belum dibayar']['before'] == 'Rp 1.900 di bulan Jan'
        assert await w.read(datetime(2027, 2, 10, 13, tzinfo=WIB)) == [('gita', ('2027-02-01', '2027-02-28'))]
        # Her access is gone. Setting it again repairs it today, and not next month.
        await w.set_role('fin', 'gita', 'member')
        await w.set_role('fin', 'carol', 'owner')
        await w.read(datetime(2027, 2, 11, 9, tzinfo=WIB))
        assert 'perlu menetapkan lagi' in (await w.shown('carol'))['Belum dibayar']['problem']
        assert (await w.target('carol', goal=1000))[0]['starts_on'] == '2027-02-11'
        row = (await w.shown('carol'))['Belum dibayar']
        assert (row['problem'], row['now']) == (None, 'Rp 3 sejauh ini di bulan Feb')
        assert [(row.set_by, row.ends_on) for row in await w.saved()] == [('gita', '2027-02-10'), ('carol', None)]
        # Someone who loses the team while others are being read is not read any more.
        assert (await w.target('carol', name='Lain', goal=1))[0]['saved']
        real, asked = w.numbers._read_number, []

        async def slow(_request, user, *args, **kwargs):
            asked.append(user.id)
            await w.set_role('fin', 'carol', 'member')
            return await real(_request, user, *args, **kwargs)

        with patch.object(w.numbers, '_read_number', slow):
            await w.read(datetime(2027, 2, 12, 9, tzinfo=WIB))
        assert asked == ['carol']

    async with Desk() as w:
        # A goal with an end counts until that day, and gets V3's corrections for one more week.
        w.erp.totals = {'2027-01-01': '10'}
        assert (await w.target('gita', ends_on='2027-01-20'))[0]['saved']
        w.erp.totals = {'2027-01-01': '12'}
        await w.read(datetime(2027, 1, 21, 9, tzinfo=WIB))
        row = (await w.shown('gita'))['Belum dibayar']
        assert (row['now'], row['ends_on']) == ('Rp 12 di bulan Jan', '2027-01-20')
        assert await w.read(datetime(2027, 1, 28, 9, tzinfo=WIB)) == [] and await w.shown('gita') == {}
        # What is unpaid now has no month, so V3 gets no dates.
        w.erp.totals = {None: '77'}
        result, card = await w.target('gita', date_basis='current_receivables')
        assert result['saved'] and 'Angkanya Rp 77 sekarang.' in card['question'] and w.erp.asked == [('gita', None)]


async def _check_sheet():
    """One cell, or the last filled one of a column, as Google shows it."""
    async with Desk() as w:
        sheet = {'sheet': SHEET, 'cell': "'Laba Rugi'!C2:C", 'goal': 32, 'better': 'lower'}
        w.cells = [['30,1%'], [], ['31,5%'], [''], []]
        result, card = await w.target('gita', name='Biaya makanan', **sheet)
        assert result['saved'] and w.erp.asked == []
        assert w.ranges == [{'spreadsheetId': '1AbCdEfGhIjKlMnOpQrStUvWxYz012345', 'range': "'Laba Rugi'!C2:C"}]
        assert 'maksimal 32%, dihitung per bulan. Angkanya 31,5% sekarang. Sumbernya Google Sheets' in card['question']
        row = (await w.shown('carol'))['Biaya makanan']
        assert (row['now'], row['url']) == ('31,5% sekarang', 'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz012345/edit')

        # 1.250 can be read in two ways, so Wilo asks. After the answer it stays that way.
        w.cells = [['1.250']]
        result, card = await w.target('gita', name='Unit', **{**sheet, 'unit': 'unit'})
        assert card is None and 'thousands or decimals' in result['error']
        result, card = await w.target('gita', name='Unit', **{**sheet, 'unit': 'unit', 'decimals': 'comma'})
        assert result['saved'] and 'Angkanya 1.250 unit sekarang' in card['question']
        for cells, text in (
            ([['1', '2']], 'more than one column'), ([], 'no exact number'), ([['Belum ada']], 'no exact number'), (None, 'could not be read'),
        ):
            w.cells = cells
            assert text in (await w.target('gita', name='Lain', **sheet))[0]['error'], cells
        for change, text in (({'cell': 'Ringkasan'}, 'full Google Sheets link'), ({'sheet': 'https://jahat.test/d/1'}, 'full Google Sheets link')):
            assert text in (await w.target('gita', name='Lain', **{**sheet, **change}))[0]['error']
        for grant, text in (({'client_id': 'x', 'action': 'connect'}, 'has to be connected'), ({'failed': True}, 'could not be read'), (None, 'could not be read')):
            w.cells, w.grant = [['5%']], grant
            assert text in (await w.target('gita', name='Lain', **sheet))[0]['error'], grant
        w.grant = {'access_token': 'fixture'}

        async def after(hours, cells):
            w.cells = cells
            await w.read(START.replace(day=9) + hours * HOUR)
            return {name: (row['now'], row['problem']) for name, row in (await w.shown('gita')).items()}

        # The cell lost its %, so 0,315 would look far better than it is.
        seen = await after(0, [['0,315']])
        assert seen['Biaya makanan'] == ('31,5% sekarang', 'Selnya tidak berisi satu angka lagi.')
        assert (await after(1, [['33%']]))['Biaya makanan'] == ('33% sekarang', None)
        # A new goal for February is saved now. Until then January goes on, also for the new one.
        assert (await w.target('gita', name='Biaya makanan', **{**sheet, 'goal': 30}))[0]['starts_on'] == '2027-02-01'
        w.cells = [['35%']]
        await w.read(datetime(2027, 1, 30, 9, tzinfo=WIB))
        # In February the sheet has a new row. January keeps its last number.
        w.cells = [['35%'], ['29%']]
        await w.read(datetime(2027, 2, 1, 9, tzinfo=WIB))
        row = (await w.shown('gita'))['Biaya makanan']
        assert (row['now'], row['before'], row['goal']) == ('29% sekarang', '35% terakhir dibaca', 'maksimal 30%')
        # The same amount in a shorter form would look a million times better than it is.
        w.cells = [['Rp 1.250.000.000 total'.removesuffix(' total')]]
        assert (await w.target('gita', name='Hutang', **{**sheet, 'goal': 1_000_000_000}))[0]['saved']
        for hour, cell in enumerate(('Rp 1,25 abc', '1,25 unit', 'Rp 1,25 mlr')):
            w.cells = [[cell]]
            await w.read(datetime(2027, 2, 2, 9 + hour, tzinfo=WIB))
            row = (await w.shown('gita'))['Hutang']
            assert (row['now'], row['reached'], row['problem']) == (
                'Rp 1.250.000.000 sekarang', False, 'Selnya tidak berisi satu angka lagi.'
            ), cell


async def _check_week():
    """On Monday heads read the company's numbers with what helps them, and leaders those of their teams."""
    from open_webui.utils import chat as model, wilo_week

    async with Desk() as w:
        async def week(user, note='Lihat Belum dibayar 90 dulu.'):
            generate = AsyncMock(return_value={'choices': [{'message': {'role': 'assistant', 'content': note}}]})
            with patch.object(model, 'generate_chat_completion', generate):
                text = await wilo_week.week_brief(None, SimpleNamespace(id=user), 'chat', w.clock.now, {})
            return text, generate.await_args_list

        w.erp.totals = {'2027-01-01': '500', '2026-12-01': '900', '2027-01-04': '7', '2026-12-28': '9', '2027-01-11': '0'}
        assert (await w.target('eka', name='Laba *kotor*', goal=1000, better='higher'))[0]['saved']
        assert (await w.target('gita', name='Belum dibayar 90', goal=400, helps='Laba *kotor*'))[0]['saved']
        w.erp.unit = ''
        assert (await w.target('dina', name='Kiriman', goal=8, better='higher', period='week'))[0]['saved']
        await w.read(MONDAY.replace(hour=7))
        w.clock.set(MONDAY.replace(hour=7, minute=30))
        company = (
            'Target perusahaan:\n\n- Laba \\*kotor\\*: Rp 500 di bulan Jan, targetnya minimal Rp 1.000. Rp 900 di bulan Des. '
            'Dibantu Finance: Belum dibayar 90 Rp 500 (maksimal Rp 400).'
        )
        text, [call] = await week('gita')
        assert text == (
            f'{company}\n\nMinggu lalu di tim kamu:\n\n'
            '- Finance, Belum dibayar 90: Rp 500 di bulan Jan, targetnya maksimal Rp 400. Rp 900 di bulan Des.\n\n'
            'Catatan Wilo: Lihat Belum dibayar 90 dulu.'
        ), text
        # Too low in the middle of a month says nothing yet, so the note is only about what is too high.
        facts = json.loads(call.args[1]['messages'][1]['content'])
        assert [row['target'] for row in facts['missed_numbers']] == ['Belum dibayar 90']
        assert not any(word in str(facts).casefold() for word in ('gita', 'eka', 'dina'))
        # A note with a number of its own is dropped.
        assert (await week('gita', 'Sudah naik 500 dari bulan lalu.'))[0].endswith('Rp 900 di bulan Des.')
        # Fitri reads the company's number and her own teams, but not the line of Finance.
        text, [call] = await week('fitri', 'Kejar Kiriman minggu ini.')
        assert text == (
            f'{company}\n\nMinggu lalu di tim kamu:\n\n- Import Ops, Kiriman: 7 di minggu 4 Jan, targetnya minimal 8. 9 di minggu 28 Des.'
            '\n\nCatatan Wilo: Kejar Kiriman minggu ini.'
        ), text
        assert (await week('dina'))[0].startswith('Minggu lalu di tim kamu:\n\n- Import Ops, Kiriman: 7')
        assert await week('alice') == (None, []) and await week('carol') == (None, [])

        # January ended on a Sunday, so that Monday judges it. February ends on a Sunday too, and March on a Wednesday.
        w.erp.unit = 'IDR'
        for first, value in (('2027-02-01', '800'), ('2027-03-01', '600'), ('2027-04-01', '1')):
            w.erp.totals[first] = value
        for at, missed in (
            (datetime(2027, 2, 1), 'Rp 500'), (datetime(2027, 2, 8), None), (datetime(2027, 3, 1), 'Rp 800'),
            (datetime(2027, 3, 29), None), (datetime(2027, 4, 5), 'Rp 600'), (datetime(2027, 4, 12), None),
        ):
            if at.day == 5:  # Set on 2 April, so nobody promised anything for March.
                w.clock.set(at.replace(day=2, hour=9, tzinfo=WIB))
                assert (await w.target('eka', name='Kas', goal=1000, better='higher'))[0]['saved']
            await w.read(at.replace(hour=7, tzinfo=WIB))
            w.clock.set(at.replace(hour=7, minute=30, tzinfo=WIB))
            # The names of what helps it can have digits too.
            text, calls = await week('eka', 'Laba kotor belum tercapai. Bicarakan Belum dibayar 90.')
            facts = json.loads(calls[0].args[1]['messages'][1]['content']) if calls else {'missed_numbers': []}
            found = {row['target']: row for row in facts['missed_numbers']}
            assert found.get('Laba *kotor*', {}).get('number') == missed and 'Kas' not in found, at
            if missed:
                assert text.endswith('Catatan Wilo: Laba kotor belum tercapai. Bicarakan Belum dibayar 90.'), text
                # Fitri reads that name only as something that helps the company.
                text, [call] = await week('fitri', 'Tanyakan Belum dibayar 90 ke Finance.')
                facts = json.loads(call.args[1]['messages'][1]['content'])
                assert [row['target'] for row in facts['missed_numbers'] if row['team'] != 'Import Ops'] == ['Laba *kotor*']
                assert facts['missed_numbers'][0]['helped_by'][0]['target'] == 'Belum dibayar 90'
                assert text.endswith('Catatan Wilo: Tanyakan Belum dibayar 90 ke Finance.'), text


async def _check_tool():
    """Only people who lead a team get the tool, and only in Wilo's own chat."""
    from open_webui.models.chats import _wilo_chat_id
    from open_webui.models.config import Config

    async with Desk() as w:
        for user, offered in (('gita', True), ('dina', True), ('eka', True), ('alice', False), ('admin', False)):
            assert bool(await w.offered('manage_number_target', user, _wilo_chat_id(user))) is offered, user
        assert not await w.offered('manage_number_target', 'gita', 'an-ordinary-chat')
        tool = await w.offered('manage_number_target', 'gita', _wilo_chat_id('gita'))
        properties = tool['spec']['parameters']['properties']
        assert properties['method']['enum'] == ['set', 'link', 'stop'] and tool['spec']['parameters'].get('required') == ['method']
        assert set(properties) == {
            'method', 'name', 'team', 'goal', 'better', 'period', 'dataset', 'measure', 'filters', 'date_basis', 'sheet', 'cell',
            'decimals', 'unit', 'ends_on', 'helps',
        }
        await Config.upsert({'wilo.team': ''})
        assert not await w.offered('manage_number_target', 'gita', _wilo_chat_id('gita'))


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_check_connection, _check_set, _check_versions, _check_company, _check_links, _check_reading, _check_sheet, _check_week, _check_tool):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-numbers-') as directory:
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
        _check_cells()
        asyncio.run(_check())
