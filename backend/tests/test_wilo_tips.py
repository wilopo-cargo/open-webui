"""Tips in Wilo: who reads and corrects them, private drafts, what the AI may remember, and the review of quiet chats."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_blockers import EVERYONE, Floor, refused  # noqa: E402
from test_wilo_work import DAY, HOUR, MODEL, NEXT, START, migrated  # noqa: E402

MINUTE = timedelta(minutes=1)
# Operations: Fitri leads it, Dina leads Import Ops in it, Alice and Bob work there. Finance: Gita leads it, with Carol.
# Eka leads the company. Admin is in no team.
OPERATIONS = {'alice', 'bob', 'dina', 'fitri'}
HEADS = {'eka', 'fitri', 'gita'}
TIP = 'Kalau pelanggan tidak kirim foto barang, minta foto dari gudang lewat grup gudang.'


def test_wilo_tips():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Library(Floor):
    """The same company, with tips switched on too."""

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.models.config import Config
        from open_webui.utils import wilo_review, wilo_tips

        self.tips, self.review = wilo_tips, wilo_review
        for target, name, value in (
            (wilo_tips, 'datetime', self.clock.datetime()), (wilo_tips, 'time', self.clock.time),
            (wilo_review, 'time', self.clock.time), (wilo_review, '_next_at', 0),
        ):
            self.patches.enter_context(patch.object(target, name, value))
        await Config.upsert({'wilo.tips': True})
        return self

    async def view(self, user):
        return await self.tips.tips_view(user)

    async def seen(self, user):
        """The tips this person sees, by text."""
        return {row['text']: row for row in (await self.view(user))['tips']}

    async def readers_of(self, text):
        return {user for user in EVERYONE if text in await self.seen(user)}

    async def tip(self, user, text=TIP, **about):
        """Share as the dialog does, with the readers it showed."""
        audience = about.pop('audience', None) or (await self.view(user))['audience'] or ''
        return await self.request('POST', '/chats/wilo/tips', user, json={'text': text, 'audience': audience, **about})

    async def change(self, user, text, change, new='', seen=None, why=None):
        """Change a tip as the dialog does. seen and why are what an old dialog still shows."""
        id = (await self.stored())[text].id
        body = {'change': change, 'seen': text if seen is None else seen, 'seen_why': why, 'text': new}
        return await self.request('POST', f'/chats/wilo/tips/{id}', user, json=body)

    async def stored(self):
        """Every draft and tip in the database, by text."""
        from open_webui.models.wilo import WiloTip
        from sqlalchemy import select

        async with self.db() as db:
            return {row.text: row for row in await db.scalars(select(WiloTip))}

    async def ask(self, user, method='search', text='', *, answer=0, ask=True, chat_id='chat', **values):
        """Call the tool as a chat does. Returns its answer and the card the person saw."""
        cards = []

        async def tap(event):
            cards.extend(event['data']['questions'])
            if callable(answer):
                return await answer()
            return {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': answer}}}

        result = await self.tips.team_tips(
            method, text, **values, __user__={'id': user}, __event_call__=tap if ask else None,
            __metadata__={'chat_id': chat_id},
        )
        return json.loads(result), cards[0] if cards else None

    async def chat(self, user, *messages, id=None, quiet=20, meta=None):
        """A saved chat of (minutes ago, role, text, and whatever else a message holds), last touched quiet minutes ago."""
        from open_webui.models.chats import Chat

        history = {}
        for number, (ago, role, text, *more) in enumerate(messages):
            history[f'm{number}'] = {
                'id': f'm{number}', 'parentId': f'm{number - 1}' if number else None, 'role': role, 'content': text,
                'timestamp': int((self.clock.now - ago * MINUTE).timestamp()), **(more[0] if more else {}),
            }
        values = {
            'chat': {'history': {'messages': history, 'currentId': f'm{len(messages) - 1}'}},
            'updated_at': int((self.clock.now - quiet * MINUTE).timestamp()),
        }
        async with self.db() as db:
            if chat := await db.get(Chat, id or ''):
                chat.chat, chat.updated_at = values['chat'], values['updated_at']
            else:
                db.add(Chat(id=id, user_id=user, title='Obrolan', meta=meta or {}, created_at=1, **values))
            await db.commit()

    async def reviewed(self, answer=None):
        """Run the review as in the next few minutes. Returns what the model got. Pass its answer, or an error to raise."""
        from open_webui.utils import chat

        learned = answer if isinstance(answer, Exception) else {
            'choices': [{'message': {'role': 'assistant', 'content': json.dumps(answer or {})}}]
        }
        with (
            patch.object(self.review, '_owner_model', self.owner),
            patch.object(chat, 'generate_chat_completion', AsyncMock(side_effect=[learned] * 9)) as generate,
        ):
            for _ in range(4):
                with patch.object(self.review, '_next_at', 0):
                    await self.review.review_quiet_chats(self.app)
        for call in generate.await_args_list:
            assert call.kwargs['task'] == 'wilo' and call.args[1]['model'] == 'wilo'
        return [json.loads(call.args[1]['messages'][1]['content']) for call in generate.await_args_list]

    async def owner(self, _request, user_id):
        from open_webui.models.users import Users

        model = self.grants.get(user_id)
        return (await Users.get_user_by_id(user_id), model) if model else (None, None)

    async def remember(self, user, *operations, source=None):
        """What the AI's memory tool does. Returns the error, or None when it was saved."""
        from fastapi import HTTPException
        from open_webui.models.users import Users
        from open_webui.routers.memories import UpdateMemoriesForm, update_memories

        try:
            await update_memories(
                SimpleNamespace(app=self.app, state=SimpleNamespace(metadata={'chat_id': 'chat'})),
                UpdateMemoriesForm(operations=list(operations), source=source), await Users.get_user_by_id(user),
            )
        except HTTPException as error:
            assert error.status_code == 400
            return error.detail

    async def memories(self, user):
        from open_webui.models.memories import Memories

        return {memory.content: memory for memory in await Memories.get_memories_by_user_id(user) or []}

    async def with_memory(self):
        """Switch the memory on, without a real vector database."""
        from open_webui.models.config import Config
        from open_webui.routers import memories

        self.app.state.EMBEDDING_FUNCTION = AsyncMock(return_value=[0.1])
        self.patches.enter_context(patch.object(memories, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock()))
        self.patches.enter_context(patch.object(memories, 'publish_event', AsyncMock()))
        await Config.upsert({'memories.enable': True, 'user.permissions': {'features': {'memories': True}}})


def _migration_check():
    from open_webui.models.wilo import WiloTip

    with migrated(WiloTip):
        pass


def _check_matching():
    """A tip is offered only when it is about the same thing, also in other word forms."""
    from open_webui.models.wilo import WiloTip
    from open_webui.utils.wilo_tips import _ALIKE, rank

    rows = [WiloTip(id=str(number), text=text) for number, text in enumerate((
        TIP, 'Marking yang sudah masuk kontainer tidak bisa diubah di V3. Minta tim gudang batalkan loading dulu.',
        'Klaim barang rusak butuh video unboxing dan foto label.', 'PIB ditolak kalau nama barang bahasa Inggris.',
    ))]
    for text, expected in (
        ('Pelanggan belum mengirim foto barangnya', '0'), ('Tidak bisa mengubah marking, sudah di kontainer', '1'),
        ('Asuransi menolak klaim barang yang rusak', '2'), ('Belum tahu harus mulai dari mana', None), ('', None),
        ('Printer kantor mati', None),
    ):
        score, best = rank(text, rows)[0]
        assert (best.id if score >= _ALIKE else None) == expected, (text, best.text, score)
    assert rank('apa saja', []) == []


async def _check_readers():
    """The division and all division heads read a tip, and the teams its leader allows. Adding stays with the division."""
    async with Library() as w:
        view = await w.view('alice')
        assert view['audience'] == (
            'Semua orang di Operations, serta semua kepala divisi, bisa membacanya. '
            'Pimpinan Operations bisa membukanya untuk tim lain.'
        )
        assert view['tips'] == view['drafts'] == view['solved'] == view['open_to'] == []
        response = await w.tip('alice')
        assert response.status_code == 200 and response.json()['tips']['tips'][0]['text'] == TIP
        assert await w.readers_of(TIP) == OPERATIONS | HEADS
        assert (await w.tip('carol', 'Faktur pajak dicek dulu')).status_code == 200
        assert await w.readers_of('Faktur pajak dicek dulu') == {'carol'} | HEADS
        # What the head of the company shares is for everyone in it.
        assert (await w.view('eka'))['audience'] == 'Semua orang di Contoh Group bisa membacanya.'
        assert (await w.tip('eka', 'Libur bersama dicatat di V3')).status_code == 200
        assert await w.readers_of('Libur bersama dicatat di V3') == set(EVERYONE) - {'admin'}
        # Someone who is in the company team only, without leading it, has no division to share with.
        await w.join('co', 'admin')
        assert (await w.view('admin'))['audience'] is None and await w.readers_of('Libur bersama dicatat di V3') == set(EVERYONE)
        await w.leave('admin', 'co')
        # Also while they lead a division themselves.
        await w.join('fin', 'eka', 'owner')
        assert (await w.view('eka'))['audience'] == 'Semua orang di Contoh Group bisa membacanya.'
        await w.leave('eka', 'fin')
        # Someone outside the company has nothing, also as an admin.
        assert (await w.view('admin'))['audience'] is None
        assert (await w.tip('admin', 'Halo')).status_code == 404 and await w.tips.known_tips('admin', TIP) == []

        # The leader of Finance lets Import Ops read its tips. Only leaders of that division can.
        async def allow(user, team_id, reader, reads=True):
            body = {'team_id': team_id, 'reader': reader, 'reads': reads}
            return (await w.request('POST', '/chats/wilo/tips/readers', user, json=body)).status_code

        old = (await w.view('carol'))['audience']
        assert [team['name'] for team in (await w.view('gita'))['open_to']] == ['Finance']
        assert [team['name'] for team in (await w.view('eka'))['open_to']] == ['Finance', 'Operations']
        assert (await w.view('dina'))['open_to'] == []
        for user in ('carol', 'alice', 'dina', 'fitri', 'admin'):
            assert await allow(user, 'fin', 'imp') == 404, user
        assert await allow('gita', 'co', 'imp') == await allow('gita', 'club', 'imp') == await allow('fitri', 'imp', 'fin') == 404
        for reader in ('fin', 'co', 'club', 'nope'):
            assert await allow('gita', 'fin', reader) == 404, reader
        assert await allow('gita', 'fin', 'imp') == await allow('gita', 'fin', 'imp') == 200
        [finance] = (await w.view('gita'))['open_to']
        assert [team['name'] for team in finance['teams'] if team['reads']] == ['Import Ops']
        assert [team['id'] for team in finance['teams']] == ['ops', 'imp']
        assert await w.readers_of('Faktur pajak dicek dulu') == {'carol', 'alice', 'bob', 'dina'} | HEADS
        # Reading does not mean adding: what Alice shares still goes to her own division.
        assert (await w.tip('alice', 'Dari Alice')).status_code == 200
        assert 'Dari Alice' not in await w.seen('carol')
        # Carol's open dialog named fewer readers than there are now.
        assert refused(await w.tip('carol', 'Baru', audience=old), 'Yang akan membacanya berubah', 409)
        assert (await w.view('carol'))['audience'].startswith('Semua orang di Finance dan Import Ops, serta semua')
        # Eka's dialog still shows Import Ops as a reader. What she taps changes one team and leaves the rest as it is now.
        assert await allow('gita', 'fin', 'imp', False) == await allow('eka', 'fin', 'ops') == 200
        assert (await w.view('carol'))['audience'].startswith('Semua orang di Finance dan Operations, serta semua')
        assert await allow('gita', 'fin', 'ops', False) == 200
        assert await w.readers_of('Faktur pajak dicek dulu') == {'carol'} | HEADS

        # Alice moves to Finance. She loses the old division at once, and her tip stays there.
        await w.leave('alice', 'imp', 'ops')
        await w.join('fin', 'alice')
        assert await w.readers_of(TIP) == (OPERATIONS | HEADS) - {'alice'}
        assert (await w.change('alice', TIP, 'remove')).status_code == 404
        assert 'Faktur pajak dicek dulu' in await w.seen('alice')
        # Her new leader reads the old tip as a division head, but it belongs to Operations.
        assert not (await w.seen('gita'))[TIP]['may_change'] and (await w.change('gita', TIP, 'remove')).status_code == 404
        assert (await w.seen('fitri'))[TIP]['may_change']
        # In two divisions nobody can tell who should read it.
        await w.join('ops', 'alice')
        assert (await w.view('alice'))['audience'] is None
        assert refused(await w.tip('alice', 'Untuk siapa'), 'belum tahu tim mana', 409)
        assert (await w.ask('alice', 'share', 'Untuk siapa'))[1] is None

        # Switched off, everything is gone from the screen and nothing can be shared.
        from open_webui.models.config import Config

        await Config.upsert({'wilo.tips': False})
        assert await w.view('dina') is None and await w.tips.known_tips('bob', TIP) == []
        assert refused(await w.request('POST', '/chats/wilo/tips', 'bob', json={'text': 'x', 'audience': ''}), 'belum tahu', 409)
        assert (await w.change('dina', TIP, 'right')).status_code == 404


async def _check_corrections():
    """Anyone who reads a tip can call it wrong. The author and the leaders correct it, and Wilo skips it until then."""
    async with Library() as w:
        assert (await w.tip('alice')).status_code == 200
        rights = {user: (await w.seen(user)).get(TIP) for user in EVERYONE}
        assert {user for user, row in rights.items() if row and row['may_check']} == {'dina', 'fitri', 'eka'}
        assert {user for user, row in rights.items() if row and row['may_change']} == {'alice', 'dina', 'fitri', 'eka'}
        for user in ('alice', 'bob', 'gita', 'carol', 'admin'):
            assert (await w.change(user, TIP, 'right')).status_code == 404, user
        for user in ('bob', 'gita', 'carol', 'admin'):
            assert (await w.change(user, TIP, 'edit', 'Diganti')).status_code == 404, user
            assert (await w.change(user, TIP, 'remove')).status_code == 404, user
        for user in ('carol', 'admin'):
            assert (await w.change(user, TIP, 'wrong', 'Bukan begitu')).status_code == 404, user
        assert (await w.change('dina', TIP, 'right')).status_code == 200
        assert (await w.seen('bob'))[TIP]['checked_by'] == 'Dina'

        # Bob says it is wrong. The author and her supervisor hear about it, without the text.
        for user in ('alice', 'dina', 'bob', 'fitri'):
            assert await w.inbox(user) == []
        assert refused(await w.change('bob', TIP, 'wrong', ' '), 'Tulis dulu apa yang salah')
        assert refused(await w.change('bob', TIP, 'wrong', 'Transfer Rp 500.000 dulu'), 'Jangan tulis nominal')
        assert (await w.change('bob', TIP, 'wrong', 'Gudang tidak pegang fotonya')).status_code == 200
        for user in ('alice', 'dina'):
            assert await w.inbox(user) == ['bob menandai sebuah tips salah. Wilo tidak memakainya sampai diperbaiki di Aktivitas.']
        assert await w.inbox('bob') == await w.inbox('fitri') == []
        row = (await w.seen('gita'))[TIP]
        assert (row['wrong_by'], row['wrong_why'], row['checked_by']) == ('bob', 'Gudang tidak pegang fotonya', None)
        assert (await w.ask('carol'))[0] == (await w.ask('bob'))[0] == {'tips': []}
        assert await w.tips.known_tips('bob', TIP) == []
        assert refused(await w.change('gita', TIP, 'wrong', 'Setuju'), 'baru saja berubah', 409)
        why = 'Gudang tidak pegang fotonya'
        assert refused(await w.change('gita', TIP, 'wrong', 'Setuju', why=why), 'baru saja berubah', 409)
        # Dina's screen is from before Bob's objection, so she cannot approve or correct what she did not read.
        for change in ('right', 'edit'):
            assert refused(await w.change('dina', TIP, change, 'Kata lain'), 'baru saja berubah', 409), change
        # Saving the same words again does not take the objection away.
        assert refused(await w.change('alice', TIP, 'edit', f' {TIP} ', why=why), 'Belum ada yang diubah')
        assert (await w.seen('bob'))[TIP]['wrong_why'] == why
        # Someone who read the objection can still say that the tip is right.
        assert (await w.change('fitri', TIP, 'right', why=why)).status_code == 200
        assert (await w.seen('bob'))[TIP]['checked_by'] == 'Fitri'
        assert (await w.change('bob', TIP, 'wrong', why)).status_code == 200

        # Alice corrects her own tip, so it needs a new check. An old screen cannot approve words nobody saw there.
        assert (await w.change('alice', TIP, 'edit', 'Minta foto ke gudang Guangzhou', why=why)).status_code == 200
        row = (await w.seen('bob'))['Minta foto ke gudang Guangzhou']
        assert (row['author'], row['wrong_by'], row['checked_by']) == ('alice', None, None)
        assert refused(await w.change('dina', 'Minta foto ke gudang Guangzhou', 'right', seen=TIP), 'baru saja berubah', 409)
        # A leader who rewrites it signs it, and nobody is quoted with someone else's words.
        assert (await w.change('dina', 'Minta foto ke gudang Guangzhou', 'edit', 'Fotonya ada di sistem gudang')).status_code == 200
        row = (await w.seen('alice'))['Fotonya ada di sistem gudang']
        assert (row['author'], row['checked_by'], row['may_change']) == ('Dina', 'Dina', False)
        assert (await w.ask('bob'))[0] == {'tips': [
            {'text': 'Fotonya ada di sistem gudang', 'author': 'Dina', 'date': '2027-01-08'},
        ]}
        assert (await w.change('fitri', 'Fotonya ada di sistem gudang', 'remove')).status_code == 200
        assert await w.stored() == {}
        # Two people act on the same words at the same moment. Only one of them decides.
        assert (await w.tip('alice')).status_code == 200
        answers = await asyncio.gather(
            w.change('bob', TIP, 'wrong', 'Salah'), w.change('gita', TIP, 'wrong', 'Salah juga'),
        )
        assert sorted(answer.status_code for answer in answers) == [200, 409]

    async with Library() as w:
        # The list holds the newest, and they can find every older one.
        from open_webui.models.wilo import WiloTip

        async with w.db() as db:
            db.add_all(
                WiloTip(id=f't{number}', author_id='alice', team_id='ops', text=f'Vendor nomor {number} tutup Sabtu',
                        created_at=number, shared_at=number) for number in range(120)
            )
            await db.commit()
        view = await w.view('dina')
        assert (view['total'], len(view['tips']), view['tips'][0]['text']) == (120, 100, 'Vendor nomor 119 tutup Sabtu')
        response = await w.request('GET', '/chats/wilo/tips?find=TUTUP%20nomor%203%20', 'dina')
        assert response.headers['cache-control'] == 'no-store' and response.json()['total'] == 120
        assert 'Vendor nomor 3 tutup Sabtu' in {row['text'] for row in response.json()['tips']}
        assert (await w.request('GET', '/chats/wilo/tips?find=gudang', 'dina')).json()['tips'] == []
        assert (await w.request('GET', '/chats/wilo/tips?find=vendor', 'carol')).json()['tips'] == []
        assert (await w.request('GET', '/chats/wilo/tips', 'admin')).status_code == 404


async def _check_drafts():
    """A draft belongs to its author alone. Only their tap shares it, once."""
    async with Library() as w:
        assert await w.ask('alice', 'save', f'  {TIP} ') == ({'done': True}, None)
        assert await w.ask('alice', 'save', TIP) == ({'done': True}, None)
        [draft] = (await w.view('alice'))['drafts']
        assert (draft['text'], draft['reason']) == (TIP, None)
        for user in set(EVERYONE) - {'alice'}:
            view = await w.view(user)
            assert view['drafts'] == view['tips'] == [], user
            assert (await w.ask(user))[0].get('tips', []) == []
        for user in ('bob', 'dina', 'eka'):
            assert refused(await w.tip(user, 'Diambil', draft_id=draft['id']), 'sudah tidak ada', 409), user
            assert (await w.change(user, TIP, 'remove')).status_code == 404, user
        for change in ('right', 'wrong', 'edit'):
            assert (await w.change('alice', TIP, change, 'x')).status_code == 404
        # Money and phone numbers stay in V3, for drafts and for tips.
        for text in ('Telepon Pak Budi 0812-3456-7890', 'Kurang bayar Rp 500.000'):
            for method in ('save', 'share'):
                result, card = await w.ask('alice', method, text)
                assert card is None and 'Jangan tulis nominal' in result['error']
            assert refused(await w.tip('alice', text), 'Jangan tulis nominal')
        assert refused(await w.tip('alice', 'a' * 301), '300 karakter')

        # Two taps arrive together, and the words can be changed on the way.
        answers = await asyncio.gather(*(w.tip('alice', 'Sudah diubah', draft_id=draft['id']) for _ in range(2)))
        assert sorted(answer.status_code for answer in answers) == [200, 409]
        assert set(await w.stored()) == {'Sudah diubah'} and (await w.view('alice'))['drafts'] == []
        row = (await w.stored())['Sudah diubah']
        assert row.team_id == 'ops' and row.chat_id is None

        # A blocker from a chat goes to the supervisor first, by the rules for blockers.
        assert await w.ask('alice', 'save', 'Izin belum keluar', blocked_by='waiting_team') == ({'done': True}, None)
        assert 'Use one of these' in (await w.ask('alice', 'save', 'x', blocked_by='nope'))[0]['error']
        [draft] = (await w.view('alice'))['drafts']
        assert draft['reason'] == 'waiting_team'
        assert refused(await w.tip('alice', 'Izin belum keluar', draft_id=draft['id']), 'sudah tidak ada', 409)
        audience = (await w.blockers.blockers_view('alice'))['audience']
        body = {'text': 'Izin impor belum keluar', 'audience': audience, 'draft_id': draft['id'], 'reason': 'other'}
        assert refused(await w.request('POST', '/chats/wilo/tips', 'bob', json=body), 'sudah tidak ada', 409)
        assert (await w.request('POST', '/chats/wilo/tips', 'alice', json=body)).status_code == 200
        assert await w.readers('Izin impor belum keluar') == {'alice', 'dina'}
        assert (await w.view('alice'))['drafts'] == [] and 'Izin impor belum keluar' not in await w.stored()
        # Two taps on that one arrive together too. Her leader hears about it once.
        assert await w.ask('alice', 'save', 'V3 lambat', blocked_by='system') == ({'done': True}, None)
        [draft] = (await w.view('alice'))['drafts']
        heard = len(await w.inbox('dina'))
        body = {'text': 'V3 lambat', 'audience': audience, 'draft_id': draft['id'], 'reason': 'system'}
        answers = await asyncio.gather(*(w.request('POST', '/chats/wilo/tips', 'alice', json=body) for _ in range(2)))
        assert sorted(answer.status_code for answer in answers) == [200, 409]
        assert len(await w.inbox('dina')) == heard + 1 and (await w.view('alice'))['drafts'] == []
        # A share that is refused leaves the draft where it was.
        assert await w.ask('alice', 'save', 'Gudang tutup', blocked_by='other') == ({'done': True}, None)
        [draft] = (await w.view('alice'))['drafts']
        body = {**body, 'text': 'Kurang Rp 500.000', 'draft_id': draft['id']}
        assert refused(await w.request('POST', '/chats/wilo/tips', 'alice', json=body), 'Jangan tulis nominal')
        body = {**body, 'text': 'Gudang tutup', 'audience': 'Orang lain'}
        assert refused(await w.request('POST', '/chats/wilo/tips', 'alice', json=body), 'membacanya berubah', 409)
        assert (await w.change('alice', 'Gudang tutup', 'remove')).status_code == 200

        # Shared in the chat after Wilo had kept it: the draft goes. Someone else's draft with the same words stays.
        for user in ('alice', 'bob'):
            assert (await w.ask(user, 'save', 'Nomor kontainer ada di SPB'))[0] == {'done': True}
        assert (await w.ask('alice', 'share', 'Nomor kontainer ada di SPB'))[0]['done'] is True
        assert (await w.view('alice'))['drafts'] == [] and len((await w.view('bob'))['drafts']) == 1
        for user in ('bob', 'alice'):
            assert (await w.change(user, 'Nomor kontainer ada di SPB', 'remove')).status_code in (200, 404)
        async with w.db() as db:
            from open_webui.models.wilo import WiloTip
            from sqlalchemy import delete

            await db.execute(delete(WiloTip).where(WiloTip.text == 'Nomor kontainer ada di SPB'))
            await db.commit()

        # They throw one away, and a forgotten one goes after 30 days.
        assert await w.ask('alice', 'save', 'Dibuang') == ({'done': True}, None)
        assert (await w.change('alice', 'Dibuang', 'remove')).status_code == 200
        for number in range(20):
            assert (await w.ask('alice', 'save', f'Draf nomor {number}'))[0] == {'done': True}
        assert 'Sudah ada 20 draf' in (await w.ask('alice', 'save', 'Satu lagi'))[0]['error']
        await w.check(START + 29 * DAY)
        assert len(await w.stored()) == 21
        await w.check(START + 31 * DAY)
        assert set(await w.stored()) == {'Sudah diubah'}


async def _check_solutions():
    """Wilo asks once how a blocker was solved, and shows a known solution before the next one is sent."""
    async with Library() as w:
        for number, title in ((1, 'Foto barang'), (2, 'Salah lapor'), (3, 'Masih jalan')):
            w.erp.assign(number, '101', START - DAY, title)
        w.erp.assign(9, '102', START - DAY, 'Milik Bob')
        await w.check(START)
        for number, text in ((1, 'Pelanggan belum mengirim foto barangnya'), (2, 'Tidak jadi'), (3, 'Tunggu Finance')):
            assert (await w.share('alice', number, text)).status_code == 200
        assert (await w.view('alice'))['solved'] == []
        assert (await w.answer('dina', 'Tidak jadi', 'rejected', 'Sudah bisa')).status_code == 200
        w.erp.close(1, w.clock.now + 10 * MINUTE)
        await w.check(START + NEXT)
        # Only the one V3 closed. Not the rejected one, nor the one that is still open.
        saved = await w.saved()
        assert (await w.view('alice'))['solved'] == [saved['Pelanggan belum mengirim foto barangnya'].id]
        assert (await w.view('dina'))['solved'] == []
        # What another division did for a head is no solution to a blocker, so Wilo does not ask about it.
        [row] = (await w.blockers.blockers_view('gita'))['divisions']
        assert (await w.request('POST', '/chats/wilo/blockers', 'gita', json={
            'to_team': row['id'], 'text': 'Tolong cek gudang', 'audience': row['audience'],
        })).status_code == 200
        assert (await w.answer('gita', 'Tolong cek gudang', 'resolved')).status_code == 200
        assert (await w.view('gita'))['solved'] == []

        activity = {}
        w.clock.set(START + DAY - HOUR)
        line = await w.tips.brief_tips('alice', w.clock.now, activity)
        assert line == (
            '1 hambatanmu sudah selesai. Tulis solusinya supaya temanmu tidak macet di hal yang sama. '
            'Semuanya ada di Aktivitas.'
        )
        assert await w.tips.brief_tips('alice', w.clock.now + DAY, activity) is None
        id = saved['Pelanggan belum mengirim foto barangnya'].id
        for user, other in (('bob', id), ('alice', saved['Tidak jadi'].id), ('alice', saved['Tunggu Finance'].id)):
            assert refused(await w.tip(user, blocker_id=other), 'sudah kamu bagikan', 409)
        answers = await asyncio.gather(w.tip('alice', blocker_id=id), w.tip('alice', 'Dari tab lain', blocker_id=id))
        assert sorted(answer.status_code for answer in answers) == [200, 409]
        if TIP not in await w.stored():  # Either tab can be first. The rest of this check is about this text.
            assert (await w.change('alice', 'Dari tab lain', 'edit', TIP)).status_code == 200
        assert len(await w.stored()) == 1 and (await w.view('alice'))['solved'] == []
        assert refused(await w.tip('alice', 'Lagi', blocker_id=id), 'sudah kamu bagikan', 409)
        # Dina hears about the new tip in her brief, and not again after she checked it.
        assert await w.tips.brief_tips('dina', w.clock.now, {}) == (
            'Ada 1 tips baru di Operations yang belum kamu cek. Semuanya ada di Aktivitas.'
        )
        assert await w.tips.brief_tips('bob', w.clock.now, {}) is None
        assert (await w.change('dina', TIP, 'right')).status_code == 200
        assert await w.tips.brief_tips('dina', w.clock.now, {}) is None

        # Bob runs into the same thing. Alice does not get her own tip back.
        async def known(user, text):
            response = await w.request('POST', '/chats/wilo/tips/known', user, json={'text': text})
            return [(row['text'], row['author'], row['date']) for row in response.json()]

        assert await known('alice', 'Pelanggan belum mengirim foto') == []
        assert (await w.stored())[TIP].suggested_at is None
        assert await known('bob', 'Printer kantor mati') == []
        assert await known('carol', 'Pelanggan belum mengirim foto') == []
        assert await known('bob', 'Pelanggan belum mengirim foto') == [(TIP, 'alice', '2027-01-09')]
        first = (await w.stored())[TIP].suggested_at
        assert first == int(w.clock.time())
        w.clock.set(w.clock.now + HOUR)
        text = {'reason': 'waiting_customer', 'text': 'Pelanggan belum mengirim foto barang'}
        result, card = await w.call('bob', **text)
        assert card is None and result['shared'] is False and result['known_tips'][0]['text'] == TIP
        result, card = await w.call('bob', **text, tips_read=True)
        assert card and result['shared'] is True and (await w.stored())[TIP].suggested_at == first
        # After a week Wilo stops asking.
        w.erp.close(3, w.clock.now + HOUR)
        await w.check(START + 3 * DAY)
        assert len((await w.view('alice'))['solved']) == 1
        w.clock.set(START + 11 * DAY)
        assert (await w.view('alice'))['solved'] == []


async def _check_tool():
    """Offered in any saved chat of people who use Wilo. Only Bagikan on the card shares."""
    from open_webui.models.config import Config

    async with Library() as w:
        for user, expected in (('alice', True), ('dina', True), ('eka', True), ('admin', False)):
            assert bool(await w.offered('team_tips', user, 'an-ordinary-chat')) is expected, user
        assert not await w.offered('team_tips', 'alice', 'local:temporary')
        # Drafts are in Wilo's chat, so someone who never started Wilo could not find them.
        from open_webui.models.chats import Chat, _wilo_chat_id

        async with w.db() as db:
            (await db.get(Chat, _wilo_chat_id('carol'))).wilo_next_brief_at = None
            await db.commit()
        assert not await w.offered('team_tips', 'carol', 'an-ordinary-chat')
        await w.with_memory()
        found = await w.offered('update_memory', 'alice', 'an-ordinary-chat', memory=True)
        assert 'team_tips' in found['spec']['description'] and '"context"' not in found['spec']['description']
        # The same rule in a chat that is not saved, because the memory refuses work facts there too.
        assert '"context"' not in (await w.offered('update_memory', 'alice', 'local:temporary', memory=True))['spec']['description']
        assert '"context"' in (await w.offered('update_memory', 'admin', 'an-ordinary-chat', memory=True))['spec']['description']
        tool = await w.offered('team_tips', 'alice', 'an-ordinary-chat')
        assert set(tool['spec']['parameters']['properties']) == {'method', 'text', 'blocked_by'}
        # A background run has nobody who could decide.
        for flag in ('internal', 'subagent'):
            assert not await w.offered('team_tips', 'alice', 'an-ordinary-chat', state={flag: True})
        await Config.upsert({'wilo.tips': False})
        assert not await w.offered('team_tips', 'alice', 'an-ordinary-chat')
        assert '"context"' in (await w.offered('update_memory', 'alice', 'an-ordinary-chat', memory=True))['spec']['description']
        await Config.upsert({'wilo.tips': True})

        async def cancelled():
            return {'status': 'cancelled'}

        async def typed():
            return {'status': 'answered', 'answers': {'confirm': {'type': 'text', 'text': 'Bagikan'}}}

        for answer in (1, 2, cancelled, typed):
            result, card = await w.ask('alice', 'share', TIP, answer=answer)
            assert card and result['done'] is False
        assert (await w.ask('alice', 'share', TIP, ask=False))[0]['done'] is False and await w.stored() == {}
        result, card = await w.ask('alice', 'share', TIP)
        assert result['done'] is True and await w.readers_of(TIP) == OPERATIONS | HEADS
        assert TIP in card['question'] and 'Semua orang di Operations, serta semua kepala divisi' in card['question']

        # Finance opens its tips to more people while Carol's card is open.
        async def opened():
            assert await w.tips.set_tip_reader('gita', 'fin', 'ops', True)
            return {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': 0}}}

        result, _ = await w.ask('carol', 'share', 'Tips Finance', answer=opened)
        assert result['done'] is False and 'berubah' in result['error'] and 'Tips Finance' not in await w.stored()
        assert (await w.ask('bob', text='foto dari pelanggan'))[0]['tips'][0]['author'] == 'alice'
        assert (await w.ask('bob', text='zzzz'))[0] == {'tips': []}


async def _check_memory():
    """Where tips are on, the AI remembers only how someone likes to work. What they type in Settings is theirs."""
    from open_webui.models.config import Config
    from open_webui.models.memories import Memories

    async with Library() as w:
        await w.with_memory()
        old = await Memories.insert_new_memory('alice', 'Vendor X minta packing list', 'context')
        for operation in (
            {'action': 'add', 'content': 'Vendor Y tutup Sabtu', 'type': 'context'},
            {'action': 'add', 'content': 'Vendor Y tutup Sabtu'},
            {'action': 'replace', 'id': old.id, 'content': 'Vendor Y tutup Sabtu', 'type': 'context'},
            {'action': 'replace', 'id': old.id, 'content': 'Vendor Y tutup Sabtu'},
        ):
            assert 'team_tips' in await w.remember('alice', operation), operation
            # The review after each chat never tries again, so it keeps what is allowed and drops the rest.
            assert await w.remember('alice', operation, source='background_review') is None
        assert set(await w.memories('alice')) == {'Vendor X minta packing list'}
        likes = {'action': 'add', 'content': 'Suka poin singkat', 'type': 'user'}
        assert await w.remember('alice', operation, likes, source='background_review') is None
        assert set(await w.memories('alice')) == {'Vendor X minta packing list', 'Suka poin singkat'}
        [liked] = [memory for text, memory in (await w.memories('alice')).items() if text == 'Suka poin singkat']
        assert await w.remember('alice', {'action': 'remove', 'id': liked.id}) is None
        # It wanted to merge two facts into one. The new one is refused, so the old one is not removed either.
        second = await Memories.insert_new_memory('alice', 'Vendor X minta PO', 'context')
        merged = {'action': 'replace', 'id': old.id, 'content': 'Vendor X minta packing list dan PO', 'type': 'context'}
        gone = {'action': 'remove', 'id': second.id}
        assert await w.remember('alice', merged, gone, source='background_review') is None
        assert set(await w.memories('alice')) == {'Vendor X minta packing list', 'Vendor X minta PO'}
        assert await w.remember('alice', gone, source='background_review') is None
        assert set(await w.memories('alice')) == {'Vendor X minta packing list'}
        # One refused change keeps the others out too, so nothing is saved by half.
        wish = {'action': 'add', 'content': 'Balas singkat saja', 'type': 'user'}
        assert 'team_tips' in await w.remember('alice', wish, {'action': 'add', 'content': 'Vendor Y', 'type': 'context'})
        assert set(await w.memories('alice')) == {'Vendor X minta packing list'}
        assert await w.remember('alice', wish) is None
        assert await w.remember('alice', {'action': 'remove', 'id': old.id}) is None
        assert set(await w.memories('alice')) == {'Balas singkat saja'}
        # Their own words in Settings, someone outside the company, and tips switched off.
        from open_webui.models.users import Users
        from open_webui.routers.memories import AddMemoryForm, add_memory

        typed = AddMemoryForm(content='Vendor Z di Surabaya', type='context')
        await add_memory(SimpleNamespace(app=w.app, state=SimpleNamespace()), typed, await Users.get_user_by_id('alice'))
        assert (await w.memories('alice'))['Vendor Z di Surabaya'].type == 'context'
        fact = {'action': 'add', 'content': 'Fakta', 'type': 'context'}
        assert await w.remember('admin', fact) is None
        await Config.upsert({'wilo.tips': False})
        assert await w.remember('alice', fact) is None


async def _check_review():
    """Quiet chats are read once, without what was read before, and nothing in them is shared."""
    from open_webui.models.chats import Chat
    from open_webui.models.memories import Memories
    from sqlalchemy import update

    async with Library() as w:
        await w.with_memory()
        w.clock.set(START + DAY)
        await w.chat('alice', (25, 'user', 'Vendor X minta packing list'), (24, 'assistant', 'b' * 400), id='work')
        await w.chat('dina', (5, 'user', 'Masih mengetik'), id='busy', quiet=5)
        await w.chat('bob', (2000, 'user', 'Sudah lama'), id='old', quiet=1500)
        await w.chat('bob', (30, 'user', 'Jalan sendiri'), id='robot', meta={'automation_id': 'a1'})
        await w.chat('bob', (30, 'user', 'Sub-agen'), id='child', meta={'internal': True, 'parent_chat_id': 'work'})
        await w.chat('admin', (30, 'user', 'Bukan karyawan'), id='outside')
        await w.chat('bob', (30, 'assistant', 'Hanya jawaban'), id='silent')
        wrong = await Memories.insert_new_memory('alice', 'Vendor X minta packing list 2 hari sebelumnya', 'user',
                                                 meta={'created_by': 'tool', 'chat_id': 'work'})
        money = await Memories.insert_new_memory('alice', 'Vendor X minta DP Rp 500.000', 'user',
                                                 meta={'created_by': 'tool', 'chat_id': 'work'})
        theirs = await Memories.insert_new_memory('alice', 'Panggil saya Al', 'user', meta={'created_by': 'manual'})
        [sent] = await w.reviewed({
            'preferences': ['Balas dengan poin singkat', ' '], 'tips': [TIP, 'Telepon 0812-3456-7890 dulu'],
            'blockers': [{'reason': 'system', 'text': 'V3 lambat sejak pagi'}],
            'misfiled': [wrong.id, money.id, theirs.id, 'made-up'],
        })
        assert sent == {
            'chat': [{'employee': 'Vendor X minta packing list'}, {'assistant': 'b' * 300}],
            'memories': ['Panggil saya Al'],
            'memories_from_this_chat': {wrong.id: wrong.content, money.id: money.content},
            'drafts': [],
        }
        drafts = {row['text']: row['reason'] for row in (await w.view('alice'))['drafts']}
        assert drafts == {TIP: None, 'V3 lambat sejak pagi': 'system', wrong.content: None}
        # The misfiled one is gone from memory. The one with an amount cannot become a tip, so it stays where it is.
        memories = await w.memories('alice')
        assert set(memories) == {money.content, 'Panggil saya Al', 'Balas dengan poin singkat'}
        assert memories['Balas dengan poin singkat'].type == 'user'
        assert memories['Balas dengan poin singkat'].meta['chat_id'] == 'work'
        for user in set(EVERYONE) - {'alice'}:
            assert (await w.view(user))['tips'] == [] and (await w.blockers.blockers_view(user))['rows'] == []
        assert await w.reviewed() == []

        # Bob left the company's teams, so his chats are his own again.
        await w.leave('bob', 'imp', 'ops', 'co')
        await w.chat('bob', (30, 'user', 'Sudah keluar'), id='left')
        assert await w.reviewed() == []

        # Later messages only. A model that fails or answers nonsense changes nothing, and the messages wait.
        w.clock.set(w.clock.now + 2 * HOUR)
        assert [sent['chat'] for sent in await w.reviewed()] == [[{'employee': 'Masih mengetik'}]]
        history = [(145, 'user', 'Vendor X minta packing list'), (144, 'assistant', 'b' * 400)]
        await w.chat('alice', *history, (20, 'user', 'Kedua'), id='work')
        assert len(await w.reviewed(ValueError('down'))) == 1
        assert await w.reviewed() == []
        w.clock.set(w.clock.now + HOUR)
        history = [(205, 'user', 'Vendor X minta packing list'), (204, 'assistant', 'b' * 400), (80, 'user', 'Kedua')]
        await w.chat('alice', *history, (20, 'user', 'Ketiga'), id='work')
        [sent] = await w.reviewed({'tips': 'bukan daftar'})
        assert sent['chat'] == [{'employee': 'Kedua'}, {'employee': 'Ketiga'}]
        assert set(sent['drafts']) == set(drafts)
        w.clock.set(w.clock.now + HOUR)
        history = [(ago + 60, role, text) for ago, role, text in history] + [(80, 'user', 'Ketiga')]
        await w.chat('alice', *history, (20, 'assistant', 'Sip'), id='work')
        [sent] = await w.reviewed({})
        assert sent['chat'] == [{'employee': 'Kedua'}, {'employee': 'Ketiga'}, {'assistant': 'Sip'}]
        assert len((await w.view('alice'))['drafts']) == 3

        # Two servers start at the same moment: one of them reads it.
        w.clock.set(w.clock.now + HOUR)
        await w.chat('alice', *[(ago + 60, role, text) for ago, role, text in history], (20, 'user', 'Keempat'), id='work')
        assert sorted(taken is None for taken in await asyncio.gather(w.review._claim('work'), w.review._claim('work'))) == [False, True]
        # Not while Wilo is paused, and not after access to it ended.
        async with w.db() as db:
            await db.execute(update(Chat).where(Chat.id == 'work').values(meta={}))
            await db.commit()
        assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})).status_code == 200
        assert await w.reviewed() == []
        assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': True})).status_code == 200
        w.grants['alice'] = None
        assert await w.reviewed() == []


async def _check_whose_words():
    """Only what the owner of a chat wrote there counts, and only as much as they allow."""
    from open_webui.models.chats import Chat, ChatImportForm, Chats
    from open_webui.models.memories import Memories
    from open_webui.models.users import Users

    async with Library() as w:
        await w.with_memory()
        w.clock.set(START + DAY)
        # Bob writes in the chat that Alice shared with him, and finished background work arrives as a message.
        await w.chat(
            'alice', (40, 'user', 'Vendor X tutup Sabtu', {'user_id': 'alice'}), (39, 'assistant', 'Oke'),
            (38, 'user', 'Saya Bob, balas dalam bahasa Inggris', {'user_id': 'bob'}), (37, 'assistant', 'Sure, Bob'),
            (36, 'user', 'HASIL SUB-AGEN', {'meta': {'internal': True, 'type': 'subagent'}}), (35, 'assistant', 'Sudah dibaca'),
            (34, 'user', 'Terima kasih'), id='shared',
        )
        [sent] = await w.reviewed()
        assert sent['chat'] == [{'employee': 'Vendor X tutup Sabtu'}, {'assistant': 'Oke'}, {'employee': 'Terima kasih'}]
        # A chat in which only others wrote is not sent at all.
        await w.chat('alice', (30, 'user', 'Dari Bob', {'user_id': 'bob'}), (29, 'assistant', 'Oke'), id='only-bob')
        assert await w.reviewed() == []

        # Bob copies a chat of Alice. Open WebUI puts his name on her words there, but they are older than his copy.
        now = int(w.clock.time())
        def message(id, parent, ago, text):
            return {'id': id, 'parentId': parent, 'role': 'user', 'content': text, 'timestamp': now - ago, 'user_id': 'bob'}

        def copied(**about):
            messages = {'c1': message('c1', None, 7200, 'Kata Alice'), 'c2': message('c2', 'c1', 1500, 'Kata Bob')}
            return ChatImportForm(
                chat={'title': 'Salinan', 'history': {'messages': messages, 'currentId': 'c2'}, **about},
                created_at=now - 1800, updated_at=now - 1200,
            )

        with patch.object(Chats, 'require_chat_creation_permission', AsyncMock()):
            await Chats.import_chats('bob', [copied(originalChatId='shared')])
        assert [sent['chat'] for sent in await w.reviewed()] == [[{'employee': 'Kata Bob'}]]

        # A thank-you in a chat from last year sends the thank-you, and not last year.
        await w.chat('alice', (600000, 'user', 'Tahun lalu'), (30, 'user', 'Makasih'), id='year')
        assert [sent['chat'] for sent in await w.reviewed()] == [[{'employee': 'Makasih'}]]
        # The model is down. Her next message comes two days later, and then both are read.
        await w.chat('alice', (30, 'user', 'Vendor Q tutup'), id='down')
        assert len(await w.reviewed(ValueError('down'))) == 1
        w.clock.set(w.clock.now + 2 * DAY)
        await w.chat('alice', (2 * 1440 + 30, 'user', 'Vendor Q tutup'), (30, 'user', 'Makasih'), id='down')
        assert [sent['chat'] for sent in await w.reviewed()] == [[{'employee': 'Vendor Q tutup'}, {'employee': 'Makasih'}]]
        # A long chat is read in parts, from the start.
        await w.chat('alice', *((100 - number, 'user', f'Pesan {number}') for number in range(50)), id='long')
        parts = [[line['employee'] for line in sent['chat']] for sent in await w.reviewed()]
        assert [len(part) for part in parts] == [40, 10] and sum(parts, []) == [f'Pesan {number}' for number in range(50)]

        # Alice pauses Wilo while the first of her chats is read. The other two stay unread.
        from open_webui.utils import chat

        for number in range(3):
            await w.chat('alice', (30, 'user', f'Antrean {number}'), id=f'queue-{number}')

        async def paused(*_args, **_kwargs):
            assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': False})).status_code == 200
            return {'choices': [{'message': {'role': 'assistant', 'content': '{}'}}]}

        with (
            patch.object(w.review, '_owner_model', w.owner), patch.object(w.review, '_next_at', 0),
            patch.object(chat, 'generate_chat_completion', AsyncMock(side_effect=paused)) as generate,
        ):
            await w.review.review_quiet_chats(w.app)
        assert generate.await_count == 1
        assert (await w.request('POST', '/chats/wilo/brief', 'alice', json={'enabled': True})).status_code == 200
        assert len(await w.reviewed()) == 2

        # She deletes a memory while the review wants to remove it too. What she likes is still kept.
        old = await Memories.insert_new_memory('alice', 'Vendor Y minta PO', 'user', meta={'created_by': 'tool', 'chat_id': 'gone'})
        await w.chat('alice', (30, 'user', 'Balas singkat ya'), id='gone')

        async def deleted(*_args, **_kwargs):
            await Memories.delete_memory_by_id(old.id)
            learned = {'preferences': ['Balas singkat'], 'misfiled': [old.id]}
            return {'choices': [{'message': {'role': 'assistant', 'content': json.dumps(learned)}}]}

        with (
            patch.object(w.review, '_owner_model', w.owner), patch.object(w.review, '_next_at', 0),
            patch.object(chat, 'generate_chat_completion', AsyncMock(side_effect=deleted)),
        ):
            await w.review.review_quiet_chats(w.app)
        assert set(await w.memories('alice')) == {'Balas singkat'}

        # Memory switched off in her own Settings: nothing is read from it or added to it. Drafts still come.
        await Users.update_user_settings_by_id('alice', {'ui': {'memory': False}})
        await w.chat('alice', (30, 'user', 'Panggil saya Al, vendor Z libur Senin'), id='private')
        [sent] = await w.reviewed({'preferences': ['Panggil saya Al'], 'tips': ['Vendor Z libur setiap Senin.']})
        assert sent['memories'] == [] and sent['memories_from_this_chat'] == {}
        assert set(await w.memories('alice')) == {'Balas singkat'}
        assert [row['text'] for row in (await w.view('alice'))['drafts']] == ['Vendor Y minta PO', 'Vendor Z libur setiap Senin.']


async def _check_brief_and_end():
    """The brief names what waits without its text. A deleted account takes its drafts along, and leaves its tips."""
    from open_webui.models.users import Users

    async with Library() as w:
        assert (await w.tip('alice')).status_code == 200
        assert (await w.ask('alice', 'save', 'Rahasia satu'))[0]['done'] and (await w.ask('alice', 'save', 'Rahasia dua'))[0]['done']
        activity = {}
        text = await w.line(activity)
        assert 'Rahasia' not in text and text.endswith(
            'Ada 2 draf dari obrolanmu yang bisa kamu bagikan ke tim. Baru kamu yang bisa melihatnya. Semuanya ada di Aktivitas.'
        )
        assert activity['tips_at'] == int(w.clock.time())
        w.clock.set(START + DAY)
        assert 'draf' not in (await w.line(activity) or '')
        # Someone in two divisions cannot share a tip, so only the blocker is mentioned. That one goes to a leader.
        for text, why in (('Tips Bob', None), ('Macet di Bob', 'system')):
            assert (await w.ask('bob', 'save', text, blocked_by=why))[0] == {'done': True}
        assert 'Ada 2 draf' in await w.tips.brief_tips('bob', w.clock.now, {})
        await w.join('fin', 'bob')
        assert 'Ada 1 draf' in await w.tips.brief_tips('bob', w.clock.now, {})
        await w.leave('bob', 'fin')
        for text in ('Tips Bob', 'Macet di Bob'):
            assert (await w.change('bob', text, 'remove')).status_code == 200
        with (
            patch('open_webui.models.auths.Auths.delete_auth_by_id', AsyncMock(return_value=True)),
            patch('open_webui.models.groups.Groups.remove_user_from_all_groups', AsyncMock()),
        ):
            await Users.delete_user_by_id('alice')
        assert set(await w.stored()) == {TIP}
        assert (await w.seen('bob'))[TIP]['author'] == 'Mantan karyawan'
        assert (await w.ask('bob'))[0]['tips'][0]['author'] == 'Mantan karyawan'


async def _check():
    from open_webui.internal.db import async_engine

    for check in (
        _check_readers, _check_corrections, _check_drafts, _check_solutions, _check_tool, _check_memory, _check_review,
        _check_whose_words, _check_brief_and_end,
    ):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-tips-') as directory:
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
        _check_matching()
        asyncio.run(_check())
