"""Blockers in Wilo: who may read and answer them at each moment, what may be shared, and the leader's Monday summary."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_targets import MONDAY, Office  # noqa: E402
from test_wilo_work import DAY, HOUR, NEXT, NS, SIGNED_IN, START, WIB, migrated  # noqa: E402

EVERYONE = ('alice', 'bob', 'carol', 'dina', 'eka', 'fitri', 'gita', 'admin')
YES = {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': 0, 'label': 'Bagikan'}}}
# Alice is in Import Ops. Dina leads it, Fitri leads Operations above it, Eka the company and Gita Finance.
LATER = {'dina', 'fitri', 'eka', 'gita'}


def test_wilo_blockers():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Floor(Office):
    """The same company, with blockers switched on."""

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.models.config import Config
        from open_webui.utils import wilo_blockers

        self.blockers = wilo_blockers
        self.patches.enter_context(patch.object(wilo_blockers, 'datetime', self.clock.datetime()))
        self.patches.enter_context(patch.object(wilo_blockers, 'time', self.clock.time))
        await Config.upsert({'wilo.blockers': True})
        return self

    async def rows(self, user):
        """What this person sees, by text."""
        return {row['text']: row for row in (await self.blockers.blockers_view(user))['rows']}

    async def readers(self, text):
        return {user for user in EVERYONE if text in await self.rows(user)}

    async def answerers(self, text):
        return {user for user in EVERYONE if (await self.rows(user)).get(text, {}).get('may_answer')}

    async def share(self, user, number, text, reason='waiting_team', audience=None):
        """Share as the dialog does, with the readers it showed. Pass others to act on an old dialog."""
        item, view = (await self.items(user))[str(number)], await self.blockers.blockers_view(user)
        return await self.request('POST', '/chats/wilo/blockers', user, json={
            'item_id': item.id, 'reason': reason, 'text': text, 'audience': audience or (view or {}).get('audience') or '',
        })

    async def saved(self):
        """Every blocker in the database, by text."""
        from open_webui.models.wilo import WiloBlocker
        from sqlalchemy import select

        async with self.db() as db:
            return {row.text: row for row in await db.scalars(select(WiloBlocker))}

    async def answer(self, user, text, answer, why=''):
        id = (await self.saved())[text].id
        return await self.request('POST', f'/chats/wilo/blockers/{id}', user, json={'answer': answer, 'why': why})

    async def join(self, team_id, user, role='member'):
        from open_webui.models.teams import TeamMember

        async with self.db() as db:
            db.add(TeamMember(id=f'new-{team_id}-{user}', team_id=team_id, user_id=user, role=role, created_at=1, updated_at=1))
            await db.commit()

    async def leave(self, user, *team_ids):
        from open_webui.models.teams import TeamMember
        from sqlalchemy import delete

        async with self.db() as db:
            await db.execute(delete(TeamMember).where(TeamMember.user_id == user, TeamMember.team_id.in_(team_ids)))
            await db.commit()

    async def call(self, user, method='share', *, answer=YES, ask=True, **values):
        """Call the tool as Wilo's chat does. Returns its answer and the card the person saw."""
        cards = []

        async def tap(event):
            assert event['type'] == 'request:user_input'
            cards.extend(event['data']['questions'])
            return await answer() if callable(answer) else answer

        with patch('open_webui.utils.models.get_available_wilo_model', AsyncMock(return_value=self.grants[user])):
            result = await self.blockers.manage_blocker(
                method, **values, __user__={'id': user}, __event_call__=tap if ask else None
            )
        return json.loads(result), cards[0] if cards else None


def refused(response, text, status=400):
    """400 asks to change the text. 409 says that something changed, so look again."""
    return response.status_code == status and text in response.json()['detail']


def _migration_check():
    from open_webui.models.wilo import WiloBlocker
    from sqlalchemy.exc import IntegrityError

    with migrated(WiloBlocker) as connection:
        insert = 'INSERT INTO wilo_blocker (id, author_id, item_id, reason, text, status, shared_at, ended_at) VALUES '
        for id, item, ended in (('a', "'1'", 5), ('b', "'1'", 'NULL'), ('c', 'NULL', 'NULL'), ('d', 'NULL', 'NULL')):
            connection.exec_driver_sql(f"{insert} ('{id}', 'u', {item}, 'other', 'x', 'shared', 1, {ended})")
        try:
            connection.exec_driver_sql(f"{insert} ('e', 'u', '1', 'other', 'x', 'shared', 1, NULL)")
        except IntegrityError:
            return
        raise AssertionError('Two open blockers for one request')


def _check_words():
    """What the code refuses to share, whoever wrote it."""
    from open_webui.utils.wilo_blockers import BlockerError, _listed, shareable

    for text in (
        'Transfer Rp 5.000.000 belum masuk', 'Butuh rp500 ribu', 'Kurang 12 juta', 'Sisa 350rb', 'Tagihan 1.250.000',
        'Biaya USD 300', 'Kurang 300 usd', 'Bayar $45', 'Selisih ¥ 90', 'Hubungi 0812-3456-7890', 'WA +62 812 3456 7890',
        'Telepon 6281234567890', 'Rekening 1234567890', 'Norek 123-456-7890', 'VA 8808 1234567890123',
        'Kurang 500.000', 'Kurang 750.000,-', 'Tagihan 12500000', 'Kurang bayar 350k', 'Rp: 500.000', '12 jutaan', 'lima juta',
        'dua ratus ribu', '300 dollar', '300$', '￥300', 'Rekening 1234 5678 90', 'BCA 123 456 7890', 'BCA1234567890',
        'BCA 12345678', '4111 1111 1111 1111', '(0812) 3456 7890', '812 3456 7890', 'WA08123456789', '021 5551234',
        '(021) 555-1234', '+86 138 1234 5678',
    ):
        try:
            shareable(text, '')
        except BlockerError:
            continue
        raise AssertionError(text)
    for text in (
        'Marking 102/WC-CONTOH belum diubah sejak 25-12-2026', 'Kontainer TEMU1234567 tertahan, izin belum keluar',
        'Task 29208 dan 29209 menunggu data 12 koli', 'Resi WC2612250001 tidak muncul di V3', 'ERP 3 kali error jam 10.30',
        'Butuh 2 dokumen: PIB dan SPPB', 'Berat 1.250 kg, volume 3,5 m3', 'Invoice INV/2026/12/000123 belum direvisi',
        'AWB 160-12345675 belum release', 'B/L 912345678 belum terbit', 'Nomor aju 000000-123456-20261225-000001 ditolak',
        'PO 2026120001 belum diapprove', 'Resi 78512345678901 tidak ketemu', 'Task 29208-29212 menunggu data',
        'HS code 8471.30.10.00 ditolak', 'Invoice INV-2026-12-000123', 'Butuh 2 ribu pcs lagi', 'Stok 1.250.000 pcs',
        'Volume 0.85 - 1.20 cbm', 'Supplier tutup libur CNY 2027', 'Rapat 2026-12-25 10:30, lanjut 26-12-2026',
    ):
        assert shareable(f'  {text}\n', '') == text
    assert (_listed([]), _listed(['A']), _listed(['A', 'B', 'C'])) == ('', 'A', 'A, B dan C')
    for text, missing in ((' \n ', 'Tulis dulu'), ('x' * 301, '300')):
        try:
            shareable(text, 'Tulis dulu')
        except BlockerError as error:
            assert missing in str(error)
        else:
            raise AssertionError(text)


async def _check_leaders():
    """Whose blocker goes to whom first."""
    async with Floor() as w:
        company = await w.company()
        assert {user: sorted(company.supervisors(user)) for user in EVERYONE} == {
            'alice': ['dina'], 'bob': ['dina'], 'carol': ['gita'], 'dina': ['fitri'], 'fitri': ['eka'], 'gita': ['eka'],
            'eka': [], 'admin': [],
        }
        assert sorted(company.heads()) == ['eka', 'fitri', 'gita']
        # Two people lead Import Ops together. Both read their people's blockers, and Fitri reads theirs.
        company.roles['bob']['imp'] = 'owner'
        assert sorted(company.supervisors('alice')) == ['bob', 'dina']
        assert company.supervisors('bob') == company.supervisors('dina') == ['fitri']
        # They never supervise each other.
        assert company.leaders('bob') == company.leaders('dina') == {'fitri', 'eka'}
        # A team without a leader falls to the one above it.
        del company.roles['dina']['imp'], company.roles['bob']['imp']
        assert company.supervisors('alice') == ['fitri']


async def _check_sharing():
    """Only an own open request, only allowed words, once, and at first only for the supervisor."""
    async with Floor() as w:
        w.erp.assign(1, '101', START - DAY, 'Ubah marking CONTOH')
        w.erp.assign(2, '102', START - DAY, 'Milik Bob')
        w.erp.assign(3, '101', START - DAY, 'Sudah ditutup')
        w.erp.close(3, START - HOUR)
        w.erp.assign(4, '105', START - DAY, 'Dibuat Alice', maker='101')
        await w.check()
        response = await w.request('GET', '/chats/wilo/activity?teams=true', 'alice')
        view = response.json()['blockers']
        assert view['rows'] == [] and view['reasons']['waiting_team'] == 'Menunggu tim lain'
        assert view['audience'] == (
            'Dina membacanya dulu. Setelah dijawab, atau kalau belum dijawab sampai 9 Jan, pimpinan di atasnya dan semua '
            'kepala divisi juga bisa membacanya.'
        )

        mine = await w.items('alice')
        for item_id in ((await w.items('bob'))['2'].id, mine['3'].id, mine['v3_made:4'].id, 'tidak-ada'):
            body = {'item_id': item_id, 'reason': 'other', 'text': 'Bukan permintaanku', 'audience': view['audience']}
            assert (await w.request('POST', '/chats/wilo/blockers', 'alice', json=body)).status_code == 409
        assert (await w.share('alice', 1, 'Izin belum keluar', reason='malas')).status_code == 422
        assert refused(await w.share('alice', 1, 'Kurang Rp 500.000'), 'nominal uang')
        assert refused(await w.share('alice', 1, '  '), 'Tulis dulu')
        # The dialog was open since yesterday, so it promised another day.
        old = view['audience'].replace('9 Jan', '8 Jan')
        assert refused(await w.share('alice', 1, 'Dialog lama', audience=old), 'Yang akan membacanya berubah', 409)
        assert not await w.readers('Izin belum keluar') and await w.inbox('dina') == []

        response = await w.share('alice', 1, 'Izin belum keluar')
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        [row] = response.json()['blockers']['rows']
        assert (row['mine'], row['open'], row['status'], row['late'], row['may_answer']) == (True, True, 'shared', False, False)
        assert (row['title'], row['waits_for']) == ('Ubah marking CONTOH', 'Dina') and row['url'].endswith('/task/1/detail')
        assert await w.readers('Izin belum keluar') == {'alice', 'dina'}
        assert await w.answerers('Izin belum keluar') == {'dina'}
        # The message stays in the inbox after the blocker is gone, so it holds neither the text nor the request.
        assert await w.inbox('dina') == ['Hambatan dari alice: Menunggu tim lain. Jawab di Aktivitas Wilo.']
        assert [await w.inbox(user) for user in ('alice', 'bob', 'fitri', 'eka', 'gita')] == [[]] * 5
        assert refused(await w.share('alice', 1, 'Sekali lagi'), 'sudah kamu bagikan', 409)
        # Someone who lost access to Wilo can neither read nor answer.
        w.grants['dina'] = None
        assert (await w.answer('dina', 'Izin belum keluar', 'confirmed')).status_code == 404
        w.grants['dina'] = w.grants['alice']

        # Without a current ERP sign-in the list is hidden, so its titles cannot be shared either.
        w.erp.assign(5, '101', START, 'Permintaan baru')
        await w.check(START + NEXT)
        await w.sign_in(token={})
        assert (await w.share('alice', 5, 'Masuk lagi dulu')).status_code == 409
        # Switched off, or without a company, nothing is shown, shared or answered.
        for form in ({'team_id': 'co'}, {'blockers': True}):
            saved = await w.request('POST', '/configs/wilo/targets', 'admin', json=form)
            assert saved.json()['blockers'] is form.get('blockers', False)
            assert await w.blockers.blockers_view('dina') is None
            assert refused(await w.share('bob', 2, 'Tidak jadi'), 'Belum ada pimpinan', 409)
            assert (await w.answer('dina', 'Izin belum keluar', 'confirmed')).status_code == 404


async def _check_moving_up():
    """After one working day without an answer, the leaders above and all heads read it too."""
    async with Floor() as w:
        from open_webui.models.config import Config

        for number, employee in ((1, '101'), (2, '102'), (3, '101')):
            w.erp.assign(number, employee, START - DAY, f'Permintaan {number}')
        await w.check()
        # Friday 09.00: Dina has until the end of Saturday. After 17.00 it counts from Saturday, and Sunday is off.
        assert (await w.share('alice', 1, 'Jumat pagi')).status_code == 200
        w.clock.set(START.replace(hour=17))
        assert (await w.share('bob', 2, 'Jumat sore')).status_code == 200
        for at, morning, evening in (
            (MONDAY.replace(day=9, hour=23, minute=59), {'dina'}, {'dina'}),
            (MONDAY.replace(day=10, hour=0), LATER, {'dina'}),
            (MONDAY.replace(hour=23, minute=59), LATER, {'dina'}),
            (MONDAY.replace(day=12, hour=0), LATER, LATER),
        ):
            w.clock.set(at)
            assert await w.readers('Jumat pagi') == {'alice', *morning}, at
            assert await w.readers('Jumat sore') == {'bob', *evening}, at
        row = (await w.rows('gita'))['Jumat pagi']
        assert (row['late'], row['status'], row['waits_for'], row['may_answer']) == (True, 'shared', 'Dina', False)
        # The heads of other divisions read it. Only the leaders above Alice can answer.
        assert await w.answerers('Jumat pagi') == {'dina', 'fitri', 'eka'}
        # A day off gives the supervisor another day.
        await Config.upsert({'wilo.holidays': ['2027-01-09']})
        w.clock.set(MONDAY)
        assert await w.readers('Jumat pagi') == {'alice', 'dina'}
        await Config.upsert({'wilo.holidays': []})

        # Someone without a leader shares with all heads at once, and each of them can answer.
        shared, _ = await w.call('eka', reason='other', text='Butuh keputusan bersama')
        assert shared == {'shared': True, 'readers': 'Semua kepala divisi akan membacanya.'}
        assert await w.readers('Butuh keputusan bersama') == {'eka', 'fitri', 'gita'}
        assert await w.answerers('Butuh keputusan bersama') == {'fitri', 'gita'}

        # Leaders cannot answer their own blocker, and neither can someone who leads the same team.
        await w.set_role('imp', 'bob', 'owner')
        assert (await w.call('dina', reason='other', text='Milik Dina'))[0]['shared']
        w.clock.set(MONDAY + 2 * DAY)
        assert await w.readers('Milik Dina') == {'dina', 'fitri', 'eka', 'gita'}
        assert await w.answerers('Milik Dina') == {'fitri', 'eka'}
        assert await w.answerers('Butuh keputusan bersama') == {'fitri', 'gita'}
        for user in ('dina', 'bob'):
            assert (await w.answer(user, 'Milik Dina', 'rejected', 'Alasan')).status_code == 404

        # Alice moves to Finance. Her old leader loses it at once, and her new one gets it.
        await w.check(MONDAY + 2 * DAY)
        assert (await w.share('alice', 3, 'Sebelum pindah')).status_code == 200
        await w.leave('alice', 'ops', 'imp')
        await w.join('fin', 'alice')
        assert await w.readers('Sebelum pindah') == {'alice', 'gita'}
        assert (await w.answer('dina', 'Sebelum pindah', 'confirmed')).status_code == 404
        # Taken back before anyone answered. It goes no further, also when she has no single leader any more.
        assert (await w.answer('alice', 'Sebelum pindah', 'resolved')).status_code == 200
        await w.join('imp', 'alice')
        w.clock.set(MONDAY + 5 * DAY)
        assert await w.readers('Sebelum pindah') == {'alice'}
        # With nobody above or beside them, there is nothing to share and no card to tap.
        company = await w.company()
        for user in ('fitri', 'gita'):
            company.roles[user] = {}
        with patch.object(w.blockers, 'load_company', AsyncMock(return_value=company)):
            result, card = await w.call('eka', reason='other', text='Tidak ada yang baca')
            assert card is None and 'Nobody above' in result['error']
            assert (await w.blockers.blockers_view('eka'))['audience'] is None


async def _check_answers():
    """Who may answer, that the first answer counts, and who reads the result."""
    async with Floor() as w:
        for number in range(1, 6):
            w.erp.assign(number, '101', START - DAY, f'Permintaan {number}')
        await w.check()
        for number, text in enumerate(('Diurus', 'Ditolak', 'Dibatalkan', 'Bersamaan', 'Selesai langsung'), 1):
            assert (await w.share('alice', number, text)).status_code == 200

        for user in ('bob', 'carol', 'fitri', 'eka', 'gita'):
            assert (await w.answer(user, 'Diurus', 'confirmed')).status_code == 404, user
        # Alice can only end her own.
        for answer in ('confirmed', 'rejected'):
            assert (await w.answer('alice', 'Diurus', answer, 'Alasan')).status_code == 404
        assert (await w.answer('dina', 'Diurus', 'hapus')).status_code == 422

        w.clock.set(START + HOUR)
        assert (await w.answer('dina', 'Diurus', 'confirmed')).status_code == 200
        row = (await w.rows('alice'))['Diurus']
        assert (row['status'], row['answered_by'], row['open'], row['late']) == ('confirmed', 'Dina', True, False)
        # From now on the leaders above and all heads read it. The others still wait for Dina.
        assert await w.readers('Diurus') == {'alice', *LATER} and await w.readers('Ditolak') == {'alice', 'dina'}
        assert await w.answerers('Diurus') == {'dina', 'fitri', 'eka'}
        assert (await w.answer('gita', 'Diurus', 'resolved')).status_code == 404
        assert refused(await w.answer('fitri', 'Diurus', 'rejected', 'Terlambat'), 'sudah dijawab', 409)
        w.clock.set(START + 2 * HOUR)
        assert (await w.answer('fitri', 'Diurus', 'resolved', 'Bukan alasan')).status_code == 200
        row = (await w.saved())['Diurus']
        # The first answer's time stays, so the pilot can measure how fast leaders answer.
        assert (row.answered_by, row.answered_at, row.ended_at, row.why) == (
            'fitri', int((START + HOUR).timestamp()), int((START + 2 * HOUR).timestamp()), None,
        )
        for user, answer in (('dina', 'resolved'), ('alice', 'resolved'), ('dina', 'confirmed')):
            assert refused(await w.answer(user, 'Diurus', answer), 'sudah dijawab', 409), (user, answer)

        assert refused(await w.answer('dina', 'Ditolak', 'rejected', ' '), 'Tulis alasannya')
        assert refused(await w.answer('dina', 'Ditolak', 'rejected', 'Hubungi 081234567890'), 'nomor HP')
        assert (await w.answer('dina', 'Ditolak', 'rejected', 'Datanya sudah ada')).status_code == 200
        for user in ('alice', 'eka', 'gita'):
            row = (await w.rows(user))['Ditolak']
            assert (row['status'], row['why'], row['open'], row['may_answer']) == ('rejected', 'Datanya sudah ada', False, False)
        # She can share it again after a rejection.
        assert (await w.share('alice', 2, 'Datanya salah')).status_code == 200

        # Taken back before anyone answered: it never reaches the leaders above.
        assert (await w.answer('alice', 'Dibatalkan', 'resolved')).status_code == 200
        w.clock.set(MONDAY)
        assert await w.readers('Dibatalkan') == {'alice', 'dina'}
        assert await w.inbox('alice') == [
            'Dina mengurus hambatanmu.', 'Fitri menandai hambatanmu selesai.',
            'Dina menilai ini bukan hambatan. Alasannya ada di Aktivitas Wilo.',
        ]
        # Two leaders answer at the same moment. One counts, and the other hears that it was answered.
        responses = await asyncio.gather(
            w.answer('dina', 'Bersamaan', 'confirmed'), w.answer('fitri', 'Bersamaan', 'rejected', 'Bukan')
        )
        assert sorted(response.status_code for response in responses) == [200, 409]
        assert len(await w.inbox('alice')) == 4
        assert (await w.answer('dina', 'Selesai langsung', 'resolved')).status_code == 200

        # What waits for an answer comes first, and what ended is shown for a week.
        assert [row['text'] for row in (await w.blockers.blockers_view('dina'))['rows']][0] == 'Datanya salah'
        w.clock.set(START + 7 * DAY + HOUR)
        assert 'Diurus' in await w.rows('eka')
        w.clock.set(START + 7 * DAY + 3 * HOUR)
        assert 'Diurus' not in await w.rows('eka') and 'Datanya salah' in await w.rows('eka')

        # Two taps on Bagikan make one blocker.
        w.erp.assign(9, '101', w.clock.now, 'Dua ketukan')
        await w.check()
        responses = await asyncio.gather(w.share('alice', 9, 'Ketukan satu'), w.share('alice', 9, 'Ketukan dua'))
        assert sorted(response.status_code for response in responses) == [200, 409]


async def _check_end():
    """A blocker ends with its request, and everything goes with the account."""
    async with Floor() as w:
        from open_webui.models.chats import Chat, _wilo_chat_id
        from open_webui.models.users import Users
        from sqlalchemy import delete

        saved = w.saved
        for number in range(1, 5):
            w.erp.assign(number, '101', START - DAY, f'Permintaan {number}')
        await w.check()
        for number, text in ((1, 'Ditutup di V3'), (2, 'Pindah ke Bob'), (3, 'Login lain'), (4, 'Ditolak')):
            assert (await w.share('alice', number, text)).status_code == 200
        assert (await w.call('alice', reason='system', text='V3 lambat sekali'))[0]['shared']
        assert (await w.answer('dina', 'Ditolak', 'rejected', 'Bukan hambatan')).status_code == 200
        w.erp.close(1, START + HOUR)
        w.erp.close(4, START + HOUR)
        w.erp.tasks['2']['owner'] = '102'
        await w.check(START + 2 * HOUR)
        ended = {text: row.status for text, row in (await saved()).items() if row.ended_at}
        assert ended == {'Ditutup di V3': 'resolved', 'Pindah ke Bob': 'resolved', 'Ditolak': 'rejected'}
        assert (len(await w.inbox('alice')), await w.answerers('Ditutup di V3')) == (1, set())

        # Another V3 login: the old login's requests are gone, and so is what blocked them. The rest stays.
        w.erp.employees['alice'] = '999'
        await w.sign_in(token=SIGNED_IN)
        for _ in range(3):
            w.clock.set(w.clock.now + NEXT)
            await w.check()
        assert not await w.items() and {text for text, row in (await saved()).items() if not row.ended_at} == {'V3 lambat sekali'}

        # Ended blockers go after 120 days, open ones stay. Deleting the account or Wilo's chat removes them all.
        w.work._forget_at = 0
        w.clock.set(START + 121 * DAY)
        await w.check()
        assert set(await saved()) == {'V3 lambat sekali'}
        assert (await w.call('carol', reason='other', text='Milik Carol'))[0]['shared']
        assert (await w.call('eka', reason='other', text='Milik Eka'))[0]['shared']
        async with w.db() as db:
            await db.execute(delete(Chat).where(Chat.id == _wilo_chat_id('carol')))
            await db.commit()
        await Users.delete_user_by_id('alice')
        assert set(await saved()) == {'Milik Carol', 'Milik Eka'}
        w.work._forget_at = 0
        await w.check()
        assert set(await saved()) == {'Milik Eka'}

    async with Floor() as w:
        # Bob takes over the V3 login that Alice has not used for a week. Her requests go, and so do their blockers.
        w.erp.assign(1, '101', START - DAY, 'Milik Alice')
        await w.check()
        assert (await w.share('alice', 1, 'Login pindah')).status_code == 200
        assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})).status_code == 200
        w.erp.employees['bob'] = '101'
        for days in (8, 8.05):
            await w.check(START + days * DAY)
        assert not await w.items('alice') and (await w.saved())['Login pindah'].status == 'resolved'


async def _check_brief():
    """Leaders hear in the morning what waits for their answer, without what was written."""
    async with Floor() as w:
        from open_webui.models.config import Config

        assert await w.line(user='dina') is None
        for number in range(1, 8):
            w.erp.assign(number, '101', START - DAY, f'Permintaan {number}')
        await w.check()
        assert (await w.share('alice', 1, 'Izin *belum* keluar')).status_code == 200
        w.clock.set(MONDAY.replace(day=9, hour=7, minute=30))
        assert await w.line(user='dina') == (
            'Ada 1 hambatan yang menunggu jawabanmu di Aktivitas:\n\n- Menunggu tim lain, dari alice, sejak kemarin'
        )
        assert await w.line(user='fitri') is None
        # From Monday the leaders above can answer too. The head of Finance only reads it.
        w.clock.set(MONDAY.replace(hour=7, minute=30))
        for user in ('dina', 'fitri', 'eka'):
            assert 'Menunggu tim lain, dari alice, sudah 3 hari' in await w.line(user=user), user
        assert await w.line(user='gita') is None
        await w.check()
        for number in range(2, 8):
            assert (await w.share('alice', number, f'Hambatan {number}')).status_code == 200
        lines = (await w.line(user='dina')).splitlines()
        assert lines[0].startswith('Ada 7 hambatan') and len(lines) == 8 and lines[-1] == '- 2 lainnya'
        assert (await w.answer('dina', 'Izin *belum* keluar', 'confirmed')).status_code == 200
        assert await w.line(user='fitri') is None

        # Someone whose request is late hears where to say what is stuck.
        hint = 'Ada yang macet? Buka Aktivitas dan pilih **Ada kendala** di permintaannya.'
        assert hint not in await w.line()
        await w.tool('dina', due_days=0, goal=90)
        w.erp.assign(20, '101', MONDAY, 'Hari ini')
        await w.check(MONDAY)
        assert hint not in await w.line()
        await w.check(MONDAY + DAY)
        assert hint in await w.line()
        await Config.upsert({'wilo.blockers': False})
        assert hint not in await w.line() and await w.line(user='dina') is None


async def _check_tool():
    """What the model can start and read. Nothing is shared without the tap."""
    async with Floor() as w:
        from open_webui.models.chats import _wilo_chat_id
        from open_webui.models.config import Config

        tool = await w.offered('manage_blocker', 'alice', _wilo_chat_id('alice'))
        properties = tool['spec']['parameters']['properties']
        assert set(properties) == {'method', 'reason', 'text', 'request', 'division', 'tips_read'} and properties['method']['enum'] == ['view', 'share']
        for chat_id in (_wilo_chat_id('bob'), 'another-chat', None):
            assert await w.offered('manage_blocker', 'alice', chat_id) is None
        await Config.upsert({'wilo.team': ''})
        assert await w.offered('manage_blocker', 'alice', _wilo_chat_id('alice')) is None
        await Config.upsert({'wilo.team': 'co', 'wilo.blockers': False})
        assert await w.offered('manage_blocker', 'alice', _wilo_chat_id('alice')) is None
        assert (await w.call('alice', 'view'))[0] == {'error': 'Blockers are switched off.'}
        await Config.upsert({'wilo.blockers': True})

        for number, title in ((31, 'Ubah marking CONTOH'), (32, 'Ubah marking LAIN'), (33, 'Klaim barang'), (34, 'Task 31')):
            w.erp.assign(number, '101', START - DAY, title)
        await w.check()
        text = {'reason': 'waiting_team', 'text': 'Izin belum keluar, butuh surat dari Finance'}
        def tap(index, label):
            return {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': index, 'label': label}}}

        typed = {'status': 'answered', 'answers': {'confirm': {'type': 'other', 'text': 'Bagikan'}}}
        # The place of the button decides, whatever label the browser sends along.
        for answer in (
            tap(2, 'Jangan'), tap(1, 'Bagikan'), tap(3, 'Bagikan'), tap(-3, 'Bagikan'), typed, {'status': 'dismissed'},
            {'error': 'Client disconnected'}, None,
        ):
            result, card = await w.call('alice', **text, request='#31', answer=answer)
            assert card and not result['shared'] and not await w.rows('alice'), answer
            assert ('next' in result) is (answer == tap(1, 'Bagikan')), answer
        # The card holds exactly what will be shared, about which request, and who reads it.
        assert (card['header'], card['question']) == (
            'Bagikan hambatan',
            'Menunggu tim lain: “Izin belum keluar, butuh surat dari Finance” '
            'Permintaan: “Ubah marking CONTOH”, judulnya ikut terlihat. '
            'Dina membacanya dulu. Setelah dijawab, atau kalau belum dijawab sampai 9 Jan, pimpinan di atasnya dan semua '
            'kepala divisi juga bisa membacanya.',
        )
        assert [option['label'] for option in card['options']] == ['Bagikan', 'Ubah', 'Jangan']

        # Two requests match, none match, a forbidden text, an unknown reason, no browser: no card at all.
        for values, error in (
            ({**text, 'request': 'ubah marking'}, 'Several open requests match'),
            ({**text, 'request': 'tidak ada'}, 'No request matches'),
            ({**text, 'text': 'Kurang Rp 500.000'}, 'nominal uang'), ({**text, 'reason': 'malas'}, 'one of these reasons'),
            ({**text, 'ask': False}, 'open in a browser'),
        ):
            result, card = await w.call('alice', **values)
            assert card is None and error in result['error'] and not await w.rows('alice'), values
        # The card stays open for minutes. What changed meanwhile stops the sharing, also after the tap.
        async def closed():
            w.erp.close(33, w.clock.now)
            await w.check(w.clock.now + NEXT)
            return YES

        async def moved():
            await w.join('fin', 'alice')
            return YES

        async def signed_out():
            await w.sign_in(token={})
            return YES

        for happens, request, error in (
            (closed, '33', 'sudah tidak ada di daftarmu'), (moved, '31', 'Yang akan membacanya berubah'),
            (signed_out, '31', 'sudah tidak ada di daftarmu'),
        ):
            result, card = await w.call('alice', **text, request=request, answer=happens)
            assert card and error in result['error'] and not await w.rows('alice'), request
            await w.leave('alice', 'fin')
        await w.sign_in(token=SIGNED_IN)
        w.erp.reopen(33, w.clock.now)
        await w.check(w.clock.now + NEXT)

        # Bob's requests are not hers to share.
        w.erp.assign(40, '102', START - DAY, 'Milik Bob')
        await w.check(w.clock.now + NEXT)
        assert (await w.call('alice', **text, request='40'))[0]['found'] == []

        assert (await w.call('alice', **text, request='klaim'))[0]['shared']
        assert (await w.rows('dina'))[text['text']]['title'] == 'Klaim barang'
        result, card = await w.call('alice', **{**text, 'text': 'Kedua kali'}, request='33')
        assert card and result == {'shared': False, 'error': 'Hambatan di permintaan ini sudah kamu bagikan.'}
        assert (await w.call('alice', reason='system', text='V3 lambat'))[0]['shared']

        seen, card = await w.call('dina', 'view')
        assert card is None and seen['open_per_reason'] == {'Menunggu tim lain': 1, 'V3 atau sistem lain bermasalah': 1}
        first = seen['blockers'][0]
        assert (first['author'], first['title'], first['since'], first['status']) == ('alice', 'Klaim barang', '2027-01-08', 'shared')
        assert (await w.call('bob', 'view'))[0]['blockers'] == (await w.call('fitri', 'view'))[0]['blockers'] == []
        # A leader above hears that there are new ones, and nothing else about them. Colleagues hear nothing.
        unread = 'open_but_only_their_supervisor_reads_them_yet'
        assert {user: (await w.call(user, 'view'))[0][unread] for user in ('dina', 'fitri', 'eka', 'bob')} == {
            'dina': 0, 'fitri': 2, 'eka': 2, 'bob': 0,
        }


async def _check_divisions():
    """The head of a division asks another one. Its head reads it first, and never its staff."""
    async with Floor() as w:
        from open_webui.models.teams import Team
        from sqlalchemy import update

        async def ask(user, team_id, text, audience=None):
            """Ask as the form does, with the readers it showed. Pass others to act on an old one."""
            rows = (await w.blockers.blockers_view(user))['divisions']
            shown = next((row['audience'] for row in rows if row['id'] == team_id), 'Tidak ditawarkan.')
            return await w.request('POST', '/chats/wilo/blockers', user, json={
                'to_team': team_id, 'text': text, 'audience': audience or shown,
            })

        offered = {user: [row['name'] for row in (await w.blockers.blockers_view(user))['divisions']] for user in EVERYONE[:-1]}
        assert offered == {
            'alice': [], 'bob': [], 'carol': [], 'dina': [], 'eka': ['Finance', 'Operations'], 'fitri': ['Finance'],
            'gita': ['Operations'],
        }
        # Only a head can ask, only another division, and never a team inside one.
        for user, team_id in (('alice', 'fin'), ('dina', 'fin'), ('gita', 'fin'), ('gita', 'imp'), ('gita', 'co'), ('gita', 'x')):
            assert refused(await ask(user, team_id, 'Tolong cek'), 'Kamu tidak bisa meminta', 409), (user, team_id)
        assert refused(await ask('gita', 'ops', 'Kurang Rp 500.000'), 'nominal uang')
        assert refused(await ask('gita', 'ops', 'Form lama', 'Semua orang membacanya.'), 'Yang akan membacanya berubah', 409)
        aimless = {'text': 'Tanpa tujuan', 'audience': (await w.blockers.blockers_view('gita'))['audience']}
        assert refused(await w.request('POST', '/chats/wilo/blockers', 'gita', json=aimless), 'kenapa macet')
        aimless['reason'] = 'other'
        assert refused(await w.request('POST', '/chats/wilo/blockers', 'gita', json=aimless), 'sudah tidak ada', 409)
        assert not await w.saved()

        [row] = (await w.blockers.blockers_view('gita'))['divisions']
        assert row['audience'] == (
            'Fitri membacanya dulu. Setelah dijawab, atau kalau belum dijawab sampai 9 Jan, pimpinan perusahaan dan semua '
            'kepala divisi juga bisa membacanya.'
        )
        assert (await ask('gita', 'ops', 'Tolong kirim rincian biaya gudang')).status_code == 200
        text = 'Tolong kirim rincian biaya gudang'
        row = (await w.rows('fitri'))[text]
        assert (row['reason'], row['asked'], row['waits_for'], row['may_answer']) == ('Permintaan ke Operations', True, 'Fitri', True)
        assert await w.readers(text) == {'gita', 'fitri'} and await w.answerers(text) == {'fitri'}
        assert await w.inbox('fitri') == ['Gita minta bantuan Operations. Lihat di Aktivitas Wilo.']
        assert [await w.inbox(user) for user in ('alice', 'dina', 'eka')] == [[]] * 3

        # Nobody answered for a working day. All heads read it, and those who lead that division can answer.
        w.clock.set(MONDAY.replace(hour=7, minute=30))
        assert await w.readers(text) == {'gita', 'fitri', 'eka'} and await w.answerers(text) == {'fitri', 'eka'}
        await w.edit_team('ops', name='Operations *Pusat*')
        for user in ('fitri', 'eka'):
            assert await w.line(user=user) == (
                'Ada 1 permintaan yang menunggu jawabanmu di Aktivitas:\n\n'
                '- Permintaan ke Operations \\*Pusat\\*, dari Gita, sudah 3 hari'
            )
        assert await w.line(user='gita') is None
        assert (await w.answer('gita', text, 'confirmed')).status_code == 404
        assert (await w.answer('dina', text, 'confirmed')).status_code == 404
        assert (await w.answer('fitri', text, 'rejected', 'Datanya ada di V3')).status_code == 200
        assert (await w.rows('eka'))[text]['why'] == 'Datanya ada di V3'
        assert await w.inbox('gita') == ['Fitri tidak bisa membantu permintaanmu. Alasannya ada di Aktivitas Wilo.']

        # Several can be open at once. One that is taken back goes no further.
        for words in ('Permintaan kedua', 'Permintaan ketiga'):
            assert (await ask('gita', 'ops', words)).status_code == 200
        assert (await w.answer('gita', 'Permintaan kedua', 'resolved')).status_code == 200
        assert (await w.answer('fitri', 'Permintaan ketiga', 'confirmed')).status_code == 200
        w.clock.set(MONDAY + 3 * DAY)
        assert await w.readers('Permintaan kedua') == {'gita', 'fitri'}
        assert await w.readers('Permintaan ketiga') == {'gita', 'fitri', 'eka'}
        assert (await w.answer('fitri', 'Permintaan ketiga', 'resolved')).status_code == 200
        assert (await w.inbox('gita'))[-2:] == ['Fitri mengurus permintaanmu.', 'Fitri menandai permintaanmu selesai.']

        # Together with a blocker from the team, the brief names both.
        assert (await w.call('dina', reason='system', text='V3 lambat'))[0]['shared']
        assert (await ask('eka', 'ops', 'Butuh laporan')).status_code == 200
        assert (await w.line(user='fitri')).startswith('Ada 2 hambatan atau permintaan yang menunggu')
        assert await w.readers('Butuh laporan') == {'eka', 'fitri'}

        # A division without a head: all heads read it at once, and the leader of the company answers.
        await w.set_role('ops', 'fitri', 'member')
        async with w.db() as db:
            db.add(Team(id='wh', parent_id='co', user_id='admin', name='Warehouse', is_private=True, created_at=1, updated_at=1))
            await db.commit()
        await w.join('wh', 'bob', 'owner')
        assert (await w.blockers.blockers_view('gita'))['divisions'][0]['audience'] == (
            'Pimpinan perusahaan dan semua kepala divisi akan membacanya.'
        )
        assert (await ask('gita', 'ops', 'Siapa yang urus')).status_code == 200
        assert await w.readers('Siapa yang urus') == {'gita', 'eka', 'bob'}
        assert await w.answerers('Siapa yang urus') == {'eka'}
        assert (await w.rows('gita'))['Siapa yang urus']['waits_for'] == 'Eka'
        await w.set_role('ops', 'fitri', 'owner')
        async with w.db() as db:
            await db.execute(update(Team).where(Team.id == 'ops').values(archived_at=1))
            await db.commit()
        row = (await w.rows('eka'))['Siapa yang urus']
        assert (row['reason'], row['may_answer']) == ('Permintaan ke divisi lain', True)

    async with Floor() as w:
        # In chat the card holds the exact text and who reads it.
        result, card = await w.call('gita', division='operations', text='Tolong cek stok')
        assert result['shared'] and (card['header'], card['question']) == (
            'Minta bantuan Operations',
            '“Tolong cek stok” Fitri membacanya dulu. Setelah dijawab, atau kalau belum dijawab sampai 9 Jan, pimpinan '
            'perusahaan dan semua kepala divisi juga bisa membacanya.',
        )
        assert await w.readers('Tolong cek stok') == {'gita', 'fitri'}
        for user, values, error in (
            ('alice', {'division': 'Finance'}, 'Only the head'), ('gita', {'division': 'Gudang'}, 'they mean: Operations.'),
            ('gita', {'division': 'Finance'}, 'they mean: Operations.'), ('gita', {'division': 'operations', 'ask': False}, 'browser'),
            ('gita', {'division': 'operations', 'text': 'WA 081234567890'}, 'nomor HP'),
        ):
            result, card = await w.call(user, **{'text': 'Tidak terkirim', **values})
            assert card is None and error in result['error'], values
        # The head of a third division reads it after a working day, but it is not theirs to answer.
        async with w.db() as db:
            db.add(Team(id='wh', parent_id='co', user_id='admin', name='Warehouse', is_private=True, created_at=1, updated_at=1))
            await db.commit()
        await w.join('wh', 'bob', 'owner')
        assert await w.readers('Tolong cek stok') == {'gita', 'fitri'}
        w.clock.set(MONDAY)
        assert await w.readers('Tolong cek stok') == {'gita', 'fitri', 'eka', 'bob'}
        assert await w.answerers('Tolong cek stok') == {'fitri', 'eka'}
        assert (await w.answer('bob', 'Tolong cek stok', 'confirmed')).status_code == 404
        # Two divisions with one name. The form shows who leads each, and the chat cannot.
        await w.edit_team('wh', name='Operations')
        result, card = await w.call('gita', division='operations', text='Yang mana')
        assert card is None and 'Two divisions' in result['error']
        await w.edit_team('wh', name='Warehouse')
        # Nobody else leads anything yet, so there is nobody to ask.
        company = await w.company()
        for user in ('fitri', 'eka', 'bob'):
            company.roles[user] = {}
        with patch.object(w.blockers, 'load_company', AsyncMock(return_value=company)):
            assert (await w.blockers.blockers_view('gita'))['divisions'] == []
        result, card = await w.call('gita', division='operations', text='Tidak jadi', answer={'status': 'dismissed'})
        assert card and not result['shared'] and set(await w.saved()) == {'Tolong cek stok'}


async def _check_week():
    """Leaders get last week's numbers once a week. The model only adds a note, and never a number."""
    from open_webui.models.chat_messages import ChatMessages
    from open_webui.models.chats import Chat, _wilo_chat_id
    from open_webui.models.config import Config
    from open_webui.utils import chat as model, wilo, wilo_summary, wilo_week

    def says(text):
        return AsyncMock(return_value={'choices': [{'message': {'role': 'assistant', 'content': text}}]})

    async with Floor() as w:
        async def week(user, activity=None, answer=None):
            """This leader's summary now, and the calls to the model."""
            generate = answer or says('Import Ops paling jauh dari targetnya. Mulai dari yang paling lama terbuka.')
            with patch.object(model, 'generate_chat_completion', generate):
                text = await wilo_week.week_brief(
                    None, SimpleNamespace(id=user), 'chat', w.clock.now, {} if activity is None else activity
                )
            return text, generate.await_args_list

        await w.tool('dina', due_days=0, goal=90)
        for number, title in ((1, 'Tepat waktu'), (2, 'Selesai telat'), (3, 'Rahasia terbuka')):
            w.erp.assign(number, '101', START, title)
        w.erp.close(1, START + HOUR)
        w.erp.close(2, START + DAY)
        await w.check()
        monday = MONDAY.replace(hour=7)
        # V3 is down on Monday, so nobody knows about the open one yet.
        w.clock.set(monday.replace(minute=30))
        assert (await week('dina'))[0].splitlines()[2] == (
            '- Import Ops: 1 dari 2 tepat waktu (50%), targetnya 90%. 1 belum pasti.'
        )
        await w.check(monday)
        w.clock.set(monday.replace(minute=30))
        lines = (
            'Minggu lalu di tim kamu:\n\n'
            '- Import Ops: 1 dari 3 tepat waktu (33%), targetnya 90%. 1 masih lewat batas.'
        )
        note = '\n\nCatatan Wilo: Import Ops paling jauh dari targetnya. Mulai dari yang paling lama terbuka.'
        for user in ('dina', 'fitri', 'eka'):
            text, [call] = await week(user)
            assert text == lines + note, user
        # The note never gets people's names or the titles of their requests.
        sent = json.loads(call.args[1]['messages'][1]['content'])
        assert sent['teams'][0]['percent_on_time'] == 33 and sent['blockers'] == []
        assert not any(word in str(call.args[1]).casefold() for word in ('alice', 'dina', 'rahasia'))
        # Nothing for someone who leads nobody, or whose teams have nothing to count.
        for user in ('alice', 'gita'):
            assert await week(user) == (None, [])
        # The numbers stand alone when the model fails, uses a number of its own, or writes a link.
        async def slow(*_args, **_kwargs):
            await asyncio.sleep(0.5)
            return says('Catatan yang terlambat.').return_value

        with patch.object(wilo_summary, '_NOTE_SECONDS', 0.05):
            assert (await week('dina', answer=AsyncMock(side_effect=slow)))[0] == lines
        for answer in (
            AsyncMock(side_effect=ValueError), says('Ada 2 yang telat.'), says('Buka https://jahat.test'), says(''), says('a' * 701),
        ):
            assert (await week('dina', answer=answer))[0] == lines
        # A digit in a name is no number, and formatting is removed.
        text, _ = await week('dina', answer=says('**V3** lambat di Import Ops. Tanya IT & gudang.'))
        assert text == f'{lines}\n\nCatatan Wilo: V3 lambat di Import Ops. Tanya IT \\& gudang.'

        # Blockers count by cause, with their text only for the note. She does not read her own as her team's.
        assert (await w.share('alice', 3, 'Tunggu konfirmasi dari Finance')).status_code == 200
        assert (await w.call('dina', reason='system', text='V3 lambat'))[0]['shared']
        assert (await w.call('bob', reason='waiting_team', text='Tunggu gudang'))[0]['shared']
        text, [call] = await week('dina')
        assert text == f'{lines}\n\nHambatan yang masih terbuka: Menunggu tim lain (2). Isinya ada di Aktivitas.{note}'
        blockers = json.loads(call.args[1]['messages'][1]['content'])['blockers']
        assert blockers[0] == {
            'reason': 'Menunggu tim lain', 'text': 'Tunggu konfirmasi dari Finance', 'answered': False, 'days_open': 0,
        }
        # The head of Finance reads them once they are answered. The note leaves them to the leaders who can act.
        assert (await w.answer('dina', 'Tunggu gudang', 'confirmed')).status_code == 200
        assert await week('gita') == (
            'Hambatan yang masih terbuka: Menunggu tim lain (1). Isinya ada di Aktivitas.', [],
        )

        # A division can have a digit in its name, and the note may use that name.
        await w.edit_team('ops', name='Gudang 2')
        [division] = (await w.blockers.blockers_view('gita'))['divisions']
        body = {'to_team': 'ops', 'text': 'Cek stok', 'audience': division['audience']}
        assert (await w.request('POST', '/chats/wilo/blockers', 'gita', json=body)).status_code == 200
        text, _ = await week('fitri', answer=says('Jawab permintaan ke Gudang 2 dulu.'))
        assert text.endswith('Catatan Wilo: Jawab permintaan ke Gudang 2 dulu.')
        assert (await w.answer('gita', 'Cek stok', 'resolved')).status_code == 200
        await w.edit_team('ops', name='Operations')

        # The model can take a while. Everything is read again after it, also when the note failed.
        async def meanwhile(change, answer):
            async def generate(*_args, **_kwargs):
                await change
                return await answer()

            return (await week('dina', answer=AsyncMock(side_effect=generate)))[0]

        for answer in (says('Bantu Import Ops dulu.'), AsyncMock(side_effect=ValueError)):
            assert await meanwhile(w.set_role('imp', 'dina', 'member'), answer) is None
            await w.set_role('imp', 'dina', 'owner')
        assert (await w.call('bob', reason='missing_data', text='Belum ada foto'))[0]['shared']
        assert await meanwhile(w.answer('bob', 'Belum ada foto', 'resolved'), says('Minta fotonya hari ini.')) == (
            f'{lines}\n\nHambatan yang masih terbuka: Menunggu tim lain (2). Isinya ada di Aktivitas.'
        )

        # Once a week, also when Monday's brief was missed. Switched on later, it comes with the next brief.
        activity = {}
        await Config.upsert({'wilo.blockers': False})
        assert await week('dina', activity) == (None, []) and activity == {}
        await Config.upsert({'wilo.blockers': True})
        w.clock.set(monday + 3 * DAY)
        assert (await week('dina', activity))[0].startswith('Minggu lalu') and activity == {'week': '2027-01-11'}
        assert await week('dina', activity) == (None, [])

        # The next Monday compares with the week before. With the goal reached and nothing stuck, the model is not asked.
        for text in ('Tunggu konfirmasi dari Finance', 'V3 lambat', 'Tunggu gudang'):
            user = 'fitri' if text == 'V3 lambat' else 'dina'
            assert (await w.answer(user, text, 'resolved')).status_code == 200
        w.erp.close(3, monday + 3 * DAY)
        w.erp.assign(4, '101', monday + DAY, 'Minggu ini')
        w.erp.close(4, monday + DAY + HOUR)
        await w.check(monday + 7 * DAY)
        assert await week('dina', activity) == (
            'Minggu lalu di tim kamu:\n\n- Import Ops: 1 dari 1 tepat waktu (100%), targetnya 90%. Minggu sebelumnya 33%.', [],
        )
        # What a leader left out stays visible, also in the week before.
        item = (await w.items('alice'))['3']
        assert (await w.request('POST', f'/chats/wilo/cases/{item.id}', 'dina', json={'why': 'Sistem mati'})).status_code == 200
        assert (await week('dina', {}))[0] == (
            'Minggu lalu di tim kamu:\n\n- Import Ops: 1 dari 1 tepat waktu (100%), targetnya 90%. '
            'Minggu sebelumnya 50%, 1 tidak dihitung.'
        )
        w.clock.set(monday)
        await w.check()
        w.clock.set(monday.replace(minute=30))
        assert (await week('dina', {}))[0].splitlines()[2] == (
            '- Import Ops: 1 dari 2 tepat waktu (50%), targetnya 90%. 1 tidak dihitung.'
        )
        w.clock.set(monday + 7 * DAY)
        # A month is named, and counts up to last Sunday's month.
        await w.tool('gita', due_days=0, goal=80, period='month')
        w.erp.employees['carol'] = '103'
        from open_webui.models.oauth_sessions import OAuthSessions

        await OAuthSessions.create_session('carol', 'mcp:erp', SIGNED_IN)
        w.erp.assign(5, '103', monday + 7 * DAY, 'Milik Carol')
        w.erp.close(5, monday + 7 * DAY + HOUR)
        await w.check(monday + 7 * DAY + 2 * HOUR)
        w.clock.set(datetime(2027, 2, 1, 7, 0, tzinfo=WIB))
        assert (await week('gita', {}))[0] == (
            'Minggu lalu di tim kamu:\n\n- Finance: 1 dari 1 tepat waktu di bulan Jan (100%), targetnya 80%.'
        )

        # The real brief, in one message: the leader's own lines, then the week, then the Google summary.
        chat_id = _wilo_chat_id('dina')
        assert (await w.call('bob', reason='other', text='Butuh arahan'))[0]['shared']
        mail_token = {'access_token': 'fixture', 'refresh_token': 'fixture-refresh', 'scope': 'openid email gmail.readonly'}
        mail_session = await OAuthSessions.create_session('dina', 'mcp:gmail', mail_token)
        mail = {
            'access_token': mail_token['access_token'], 'client_id': mail_session.provider,
            'owner': wilo.google_grant_owner('dina@example.test', mail_session.id, mail_token),
            'version': wilo.google_grant_version(mail_token, 'gmail'),
        }

        async def brief(day, note):
            """That day's brief with Google connected. Returns the new message, if any, and what Wilo remembers."""
            async def summarized(*_args, activity, **_kwargs):
                activity['result'] = 'posted'
                return 'Balas email vendor.'

            w.clock.set(datetime(2027, 2, day, 7, 30, 5, tzinfo=WIB))
            before = set(await ChatMessages.get_messages_map_by_chat_id(chat_id))
            async with w.db() as db:
                (await db.get(Chat, chat_id)).wilo_next_brief_at = w.clock.time_ns() - NS
                await db.commit()
            claims = dict(await wilo.claim_due_wilo_briefs(w.clock.time_ns()))
            with (
                patch.object(wilo, 'wilo_connections', return_value={'gmail': mail}),
                patch.object(w.app.state.oauth_client_manager, 'get_oauth_token', return_value=mail_token),
                patch.object(wilo_summary, 'summarize', side_effect=summarized),
                patch.object(model, 'generate_chat_completion', note),
            ):
                await wilo.execute_wilo_brief(w.app, chat_id, claims[chat_id])
            new = [row['content'] for key, row in (await ChatMessages.get_messages_map_by_chat_id(chat_id)).items() if key not in before]
            async with w.db() as db:
                return new[0] if new else None, (await db.get(Chat, chat_id)).meta['wilo_activity']

        # Access ends while the model writes the note: nothing is posted, also not the Google summary from before.
        async def removed(*_args, **_kwargs):
            w.grants['dina'] = None
            return says('Jawab hambatan.').return_value

        grant = w.grants['dina']
        posted, activity = await brief(1, AsyncMock(side_effect=removed))
        assert posted is None and activity.get('week') is None
        w.grants['dina'] = grant
        # The list fails after the note. The summary was not posted, so the next brief has it.
        with patch('open_webui.utils.wilo_work.brief_requests', side_effect=ValueError):
            posted, activity = await brief(1, says('Jawab hambatan.'))
        assert posted == 'Balas email vendor.' and activity.get('week') is None
        posted, activity = await brief(2, says('Jawab hambatan yang masih menunggu.'))
        assert posted == (
            'Ada 1 hambatan yang menunggu jawabanmu di Aktivitas:\n\n- Lainnya, dari bob, sejak kemarin\n\n'
            'Hambatan yang masih terbuka: Lainnya (1). Isinya ada di Aktivitas.\n\n'
            'Catatan Wilo: Jawab hambatan yang masih menunggu.\n\nBalas email vendor.'
        ) and activity['week'] == '2027-02-01'

        # From March, Finance counts per week. The month before keeps its own name, and a team name shows as typed.
        await w.tool('gita', due_days=0, goal=80, period='week')
        await w.edit_team('fin', name='Finance *Pusat*')
        for number, month in ((6, 2), (7, 3)):
            at = datetime(2027, month, 3, 9, 0, tzinfo=WIB)
            w.erp.assign(number, '103', at, 'Milik Carol')
            w.erp.close(number, at + HOUR)
            await w.check(at + 2 * HOUR)
        w.clock.set(datetime(2027, 3, 8, 7, 30, tzinfo=WIB))
        assert (await week('gita', {}))[0].splitlines()[2] == (
            '- Finance \\*Pusat\\*: 1 dari 1 tepat waktu (100%), targetnya 80%. Bulan sebelumnya 100%.'
        )


async def _check():
    from open_webui.internal.db import async_engine

    for check in (
        _check_leaders, _check_sharing, _check_moving_up, _check_answers, _check_end, _check_brief, _check_tool,
        _check_divisions, _check_week,
    ):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-blockers-') as directory:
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
        _check_words()
        asyncio.run(_check())
