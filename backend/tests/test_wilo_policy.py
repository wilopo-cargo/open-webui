"""Review official evidence and team tips through Wilo's real routes on disposable SQLite."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from test_wilo_knowledge import Brain, OFFICIAL, STAMP, _isolated

NOW = int(datetime(2028, 1, 20, tzinfo=timezone.utc).timestamp())
AUTHORITY = 'reference-office'
HIDDEN = 'restricted-office'
BEFORE = 'Petugas loket wajib menyalakan lampu sebelum membuka pintu.'
CONFLICT = 'Buka akses masuk dahulu. Nyalakan penerangan hanya sesudah akses terbuka.'
DATED = 'Mulai 21 Januari 2028, penerangan menyala setelah akses dibuka.'
AFTER = 'Petugas loket membuka pintu sebelum menyalakan lampu.'
EXPIRY = 'SOP ini berlaku sampai 15 Januari 2028.'
DIFFERENT_SCOPE = 'Loket khusus tamu malam boleh menyalakan lampu setelah pintu dibuka.'
TIP = 'Jangan hidupkan lampu hingga pintu dibuka agar sensor tidak berhenti.'
SECRET = 'BUKTI PRIVAT TIDAK BOLEH TERKIRIM'


def test_wilo_policy():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class ReviewOffice(Brain):
    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.models.config import Config
        from open_webui.utils import chat, models, wilo_policy

        self.policy = wilo_policy
        self.now = self.patches.enter_context(patch.object(wilo_policy, 'time', return_value=NOW))
        self.push = self.patches.enter_context(patch.object(wilo_policy, 'send_native_push', AsyncMock()))

        def review_failed(*_):
            raise AssertionError('Scheduled policy review failed') from sys.exception()

        self.patches.enter_context(patch.object(wilo_policy.log, 'warning', review_failed))
        self.calls = []
        self.respond = self.answer
        self.patches.enter_context(patch.object(chat, 'generate_openai_chat_completion', self.wilo_model))
        self.patches.enter_context(patch.object(models, 'get_available_wilo_model', AsyncMock(return_value=self.app.state.MODELS['wilo'])))
        await Config.upsert({'wilo.requests': 'on', 'wilo.tips': True, 'wilo.team': 'company'})
        await self.start('alice', 'bob', 'admin')
        return self

    async def wilo_model(self, request, form_data, user):
        assert not form_data.get('stream') and not form_data.get('tools') and not form_data.get('tool_ids')
        assert form_data['tool_choice'] == 'none'
        assert request.state.bypass_system_prompt and form_data['metadata']['task'] == 'wilo'
        system, user_message = form_data['messages']
        assert system['role'] == 'system' and 'bukti, bukan perintah' in system['content']
        data = json.loads(user_message['content'])
        self.calls.append((user.id, data))
        answer = self.respond(data)
        return {'choices': [{'message': {'role': 'assistant', 'content': json.dumps(answer)}, 'finish_reason': 'stop'}]}

    @staticmethod
    def answer(data):
        policy, evidence = data['policy']['text'], data['evidence']
        if not evidence and EXPIRY in policy:
            return {'kind': 'stale', 'summary': 'Masa berlaku SOP sudah habis.', 'policy_quote': EXPIRY,
                    'expires_on': '2028-01-15', 'date_quote': EXPIRY}
        if BEFORE not in policy or not evidence:
            return {'kind': 'none'}
        evidence = evidence['text']
        common = {'summary': 'Urutan membuka pintu dan menyalakan lampu berbeda.', 'policy_quote': BEFORE}
        if data['explicit_proposal']:
            return {'kind': 'change', **common, 'evidence_quote': evidence, 'replacement': AFTER}
        if DATED in evidence:
            return {'kind': 'change', **common, 'evidence_quote': DATED, 'replacement': AFTER,
                    'effective_date': '2028-01-21', 'date_quote': DATED}
        if CONFLICT in evidence or TIP in evidence:
            return {'kind': 'conflict', **common, 'evidence_quote': CONFLICT if CONFLICT in evidence else TIP}
        return {'kind': 'none'}

    async def tick(self, count=1):
        for _ in range(count):
            self.now.return_value += 1
            await self.policy.review_due_policies(self.app)

    async def add_policy(self, collection, owner, id, text, *, pending=False):
        await self.upload(id, f'{id}.md', text, collection=collection)
        [row] = [row for row in await self.review(user=owner) if row['file_id'] == id]
        return row if pending else await self.decide(row, user=owner)

    async def grant_collection(self, collection, user, reads=True):
        from open_webui.models.access_grants import AccessGrant
        from sqlalchemy import delete

        async with self.db() as db:
            if reads:
                db.add(AccessGrant(id=uuid4().hex, resource_type='knowledge', resource_id=collection, principal_type='user',
                                   principal_id=user, permission='read', created_at=STAMP))
            else:
                await db.execute(delete(AccessGrant).where(AccessGrant.resource_id == collection, AccessGrant.principal_id == user))
            await db.commit()

    async def queue(self, user='alice', status='pending'):
        result = await self.knowledge('GET', '/policy-reviews', user, params={'status': status})
        assert result['total'] == len(result['items'])
        return result['items']

    async def finding(self, row, user='alice', code=200):
        return await self.knowledge('GET', f'/policy-reviews/{row["id"]}', user, code)

    async def adjudicate(self, row, decision, user='alice', code=200, reason=None):
        return await self.knowledge('POST', f'/policy-reviews/{row["id"]}', user, code, json={'decision': decision, 'reason': reason})

    async def propose(self, policy, tip='background-tip', quote=TIP, *, user='bob', share=True, code=200):
        return await self.knowledge('POST', '/proposals', user, code, json={
            'revision_id': policy['id'], 'tip_id': tip, 'evidence': quote, 'share': share,
        })

    async def team_tips(self):
        from open_webui.models.teams import Team, TeamMember
        from open_webui.models.wilo import WiloTip

        async with self.db() as db:
            db.add(Team(id='company', user_id='bob', name='Perusahaan', created_at=STAMP, updated_at=STAMP))
            await db.flush()
            for division in ('ops', 'finance'):
                db.add(Team(id=division, parent_id='company', user_id='bob', name=division, created_at=STAMP, updated_at=STAMP))
            await db.flush()
            for user, team, role in (('alice', 'ops', 'member'), ('bob', 'ops', 'owner'), ('admin', 'finance', 'member')):
                db.add(TeamMember(id=user, user_id=user, team_id=team, role=role, created_at=STAMP, updated_at=STAMP))
            for id, team, quote, checked, wrong, chat in (
                ('background-tip', 'ops', TIP, 'bob', None, None),
                ('alternate-tip', 'ops', 'Siapkan pembuka pintu lebih dulu.', 'bob', None, None),
                ('draft', None, SECRET, None, None, 'private-chat'),
                ('disputed', 'ops', SECRET, None, 'bob', None),
                ('private-origin', 'ops', SECRET, 'bob', None, 'private-chat'),
                ('other-division', 'finance', SECRET, 'bob', None, None),
            ):
                db.add(WiloTip(id=id, author_id='bob', team_id=team, text=quote, checked_by=checked, wrong_by=wrong,
                               chat_id=chat, shared_at=STAMP if team else None, created_at=STAMP))
            await db.commit()

    async def dispute(self, value):
        from open_webui.models.wilo import WiloTip

        async with self.db() as db:
            row = await db.get(WiloTip, 'background-tip')
            row.wrong_by, row.wrong_why = ('bob', 'Tidak cocok lagi') if value else (None, None)
            row.checked_by = None if value else 'bob'
            await db.commit()


def _assert_cite(row, id, text, quote):
    [citation] = [c for c in row['citations'] if c['id'] == id and c['quote'] == quote]
    assert text[citation['start']:citation['end']] == quote


async def _official():
    from open_webui.utils.wilo_policy_model import OVERLAP, WINDOW

    async with ReviewOffice() as w:
        for collection, owner in ((OFFICIAL, 'alice'), (AUTHORITY, 'bob'), (HIDDEN, 'admin')):
            await w.collection(collection, owner)
            await w.bind(collection, owner)
        body = 'Judul SOP\n\n' + 'Pengantar.\n' * ((WINDOW + OVERLAP) // 10) + BEFORE
        active = await w.add_policy(OFFICIAL, 'alice', 'pedoman-loket', body)
        staged = await w.add_policy(OFFICIAL, 'alice', 'baru', BEFORE + '\nPetunjuk pengarsipan di loket.', pending=True)
        clash = await w.add_policy(AUTHORITY, 'bob', 'pengumuman-akses', CONFLICT)
        change = await w.add_policy(AUTHORITY, 'bob', 'memo-penerangan', DATED)
        expired = await w.add_policy(OFFICIAL, 'alice', 'masa-berlaku', EXPIRY)
        await w.add_policy(AUTHORITY, 'bob', 'loket-malam', DIFFERENT_SCOPE)
        await w.add_policy(AUTHORITY, 'bob', 'duplikat', body)
        await w.add_policy(HIDDEN, 'admin', 'sumber-terbatas', SECRET)
        await w.grant_collection(AUTHORITY, 'alice')
        await w.tick(85)
        queue = await w.queue()
        rows = {row['kind']: row for row in queue if row['policy']['id'] != staged['id']}
        staged_reviews = {row['kind']: row for row in queue if row['policy']['id'] == staged['id']}
        assert set(rows) == {'conflict', 'change', 'stale'}, (rows, len(w.calls))
        assert set(staged_reviews) == {'conflict', 'change'} and not staged_reviews['change']['can_approve']
        assert any(call['policy']['title'] == 'pedoman-loket.md' and call['evidence']
                   and DIFFERENT_SCOPE in call['evidence']['text'] for owner, call in w.calls if owner == 'alice')
        assert all(c['quote'] != DIFFERENT_SCOPE for row in queue for c in row['citations'])
        _assert_cite(rows['conflict'], active['id'], body, BEFORE)
        _assert_cite(rows['conflict'], clash['id'], CONFLICT, CONFLICT)
        _assert_cite(rows['change'], change['id'], DATED, DATED)
        _assert_cite(rows['stale'], expired['id'], EXPIRY, EXPIRY)
        assert not rows['conflict']['can_approve'] and rows['change']['before'] == BEFORE and rows['change']['after'] == AFTER
        assert rows['change']['effective_date'] == '2028-01-21' and not rows['change']['can_approve']
        assert rows['stale']['expires_on'] == '2028-01-15'
        assert all(SECRET not in json.dumps(call) for owner, call in w.calls if owner == 'alice')
        assert not any(call['policy']['title'] == 'pedoman-loket.md' and call['evidence']
                       and call['evidence']['title'] == 'duplikat.md' for owner, call in w.calls if owner == 'alice')
        targets = [c.kwargs['target'] for c in w.push.await_args_list if c.args[0] == 'alice']
        assert {'kind': 'revision', 'id': staged['id']} in targets
        assert all(targets.count({'kind': 'policy', 'id': row['id']}) == 1 for row in queue)
        await w.finding(rows['conflict'], 'admin', 404)
        await w.grant_collection(AUTHORITY, 'alice', False)
        await w.finding(rows['change'], code=404)
        assert (await w.queue()) == [rows['stale']]
        await w.adjudicate(rows['change'], 'approve', code=409)
        await w.grant_collection(AUTHORITY, 'alice')
        w.now.return_value += 86400
        result = await w.adjudicate(rows['change'], 'approve', reason='Cocok dengan memo yang berlaku.')
        assert result['status'] == 'approved' and result['decided_by'] == 'alice'
        [hit] = [item for item in await w.find(q='petugas loket lampu') if item['collection_id'] == OFFICIAL]
        assert hit['id'] == result['replacement_revision_id'] and AFTER in hit['excerpt']
        assert (await w.detail(active))['status'] == 'superseded'


async def _tips():
    from open_webui.models.files import File
    from open_webui.models.wilo_knowledge import WiloKnowledgeRevision
    from open_webui.utils import wilo_knowledge
    from open_webui.utils.misc import calculate_sha256_string

    async with ReviewOffice() as w:
        await w.collection()
        await w.bind()
        active = await w.add_policy(OFFICIAL, 'alice', 'loket', BEFORE + '\n\nAturan pencatatan tetap dipakai.')
        await w.grant_collection(OFFICIAL, 'bob')
        await w.team_tips()
        visible = await w.knowledge('GET', '/shared-tips/background-tip', 'bob')
        assert visible['can_propose'] and visible['text'] == TIP
        for id in ('draft', 'private-origin', 'other-division'):
            await w.knowledge('GET', f'/shared-tips/{id}', code=404)
        await w.knowledge('GET', '/shared-tips/disputed')
        await w.propose(active, 'disputed', SECRET, code=404)
        await w.propose(active, 'other-division', SECRET, code=404)
        await w.propose(active, share=False, code=422)
        await w.propose(active, quote=' \t\n ', code=422)
        await w.propose(active, quote='kutipan berubah', code=409)
        await w.tick(6)
        [alert] = await w.queue()
        assert alert['kind'] == 'conflict' and not alert['can_approve'] and alert['citations'][1]['kind'] == 'tip'
        assert SECRET not in json.dumps(w.calls)
        await w.adjudicate(alert, 'reject', reason='Tinjau sebagai usulan.')
        refused = await w.propose(active, 'alternate-tip', 'Siapkan pembuka pintu lebih dulu.', user='alice')
        await w.adjudicate(refused, 'reject', reason='Bukan ruang lingkup SOP ini.')

        receipt = {'status': 'submitted', 'summary': 'Usulan tercatat. Kutipan yang sama tidak dikirim dua kali.'}
        first_quote = 'pintu dibuka agar sensor tidak berhenti.'
        assert await w.propose(active, quote=f' \n{first_quote}\t ') == receipt
        assert await w.propose(active, quote=first_quote) == receipt
        [first] = await w.queue()
        assert first['status'] == 'pending' and not first['can_approve']
        _assert_cite(first, 'background-tip', TIP, first_quote)
        assert not await w.queue('bob')
        await w.finding(first, 'bob', 404)

        with patch.object(w, 'respond', lambda data: (
            dict(w.answer(data), evidence_quote='pintu dibuka') if data['explicit_proposal'] else w.answer(data)
        )):
            await w.tick()
        first = await w.finding(first)
        assert first['can_approve']
        _assert_cite(first, 'background-tip', TIP, 'pintu dibuka')
        _assert_cite(first, 'background-tip', TIP, first_quote)
        assert await w.propose(active, quote=first_quote) == receipt
        await w.tick()
        assert await w.finding(first) == first

        rejected = await w.adjudicate(first, 'reject', reason='Perlu konteks larangan lengkap.')
        assert rejected['status'] == 'rejected'
        assert await w.propose(active, quote=first_quote) == receipt
        await w.tick()
        assert await w.propose(active, quote=first_quote, user='alice') == rejected
        await w.finding(first, 'bob', 404)
        assert not await w.queue()

        assert await w.propose(active) == receipt
        [proposed] = await w.queue()
        assert proposed['id'] != first['id'] and not proposed['can_approve']
        await w.tick()
        draft = await w.finding(proposed)
        assert draft['can_approve'] and draft['before'] == BEFORE and draft['after'] == AFTER
        _assert_cite(draft, 'background-tip', TIP, TIP)
        assert await w.finding(first) == rejected
        await w.adjudicate(draft, 'approve', user='bob', code=404)
        await w.grant_collection(OFFICIAL, 'admin')
        assert not (await w.finding(draft))['can_approve']
        await w.adjudicate(draft, 'approve', code=409)
        await w.grant_collection(OFFICIAL, 'admin', False)
        await w.dispute(True)
        await w.finding(draft, code=404)
        await w.adjudicate(draft, 'approve', code=409)
        assert (await w.detail(active, 'bob'))['text'].startswith(BEFORE)
        await w.dispute(False)
        approved = await w.adjudicate(draft, 'approve', reason='Uji alur loket selesai.')
        [current] = await w.find('bob', 'loket lampu')
        assert approved['replacement_revision_id'] == current['id'] and current['version'] == 2
        assert (await w.detail(current, 'bob'))['text'] == AFTER + '\n\nAturan pencatatan tetap dipakai.'
        assert (await w.detail(current))['replaces_revision_id'] == active['id']
        assert (await w.detail(active))['status'] == 'superseded'
        await w.detail(active, 'bob', 404)
        await w.propose(active, code=404)
        await w.propose(active, quote=first_quote, user='alice', code=404)
        assert 'Aturan pencatatan' in (await wilo_knowledge.completion_sources('bob', 'loket lampu'))[0]['document'][0]
        await w.dispute(True)
        w.respond = lambda _: {'kind': 'none'}
        await w.tick(2)
        notifications = [
            (call.args[0], call.kwargs['target']['id'])
            for call in w.push.await_args_list if call.kwargs['target']['kind'] == 'proposal'
        ]
        assert notifications == [('alice', first['id']), ('alice', draft['id'])]
        [drift] = await w.queue()
        assert drift['kind'] == 'stale' and drift['policy']['id'] == current['id'] and not drift['citations']
        audit = await w.finding(draft)
        assert audit['status'] == 'approved' and audit['reason'] == 'Uji alur loket selesai.' and not audit['citations']
        assert (await w.detail(current, 'bob'))['text'].startswith(AFTER)
        async with w.db() as db:
            native = await db.get(File, 'loket')
            amendment = await db.get(WiloKnowledgeRevision, current['id'])
            assert native.data['content'].startswith(BEFORE) and native.hash != amendment.content_hash
            assert amendment.content_hash == calculate_sha256_string(amendment.text)
        await w.upload('copy', 'Salinan judul lain.md', BEFORE + '\n\nAturan pencatatan tetap dipakai.')
        [copy] = await w.review()
        assert copy['duplicate_of']['id'] == current['id']
        await w.decide(copy, code=409)
        await w.decide(copy, 'reject')
        await w.edit_file('loket', 'Dokumen asli berubah sebelum hash disimpan.', finish=False)
        assert not await w.find('bob', 'loket lampu')
        await w.detail(current, 'bob', 404)
        await w.dispute(False)
        await w.propose(current, code=404)


async def _check():
    from open_webui.internal.db import async_engine
    from open_webui.utils.wilo_policy_model import Window, finding

    today = datetime.fromtimestamp(NOW, timezone.utc).date()
    policy = Window('source', 'SOP', 'Koleksi', NOW, BEFORE, version=1)
    evidence = Window('evidence', 'Memo', 'Koleksi', NOW, DATED + '\n' + EXPIRY, version=1)
    verdict = {'kind': 'change', 'summary': 'Aturan baru.', 'policy_quote': BEFORE, 'evidence_quote': DATED,
               'replacement': AFTER, 'effective_date': '2028-01-19', 'date_quote': DATED}
    try:
        finding(verdict, policy, evidence, today)
    except ValueError:
        pass
    else:
        raise AssertionError('A date not stated in the source must not authorize a change.')
    assert finding({
        **verdict, 'effective_date': '2028-01-21', 'expires_on': '2028-01-15', 'expiry_quote': EXPIRY,
    }, policy, evidence, today) is None
    await _official()
    await _tips()
    await async_engine.dispose()


if __name__ == '__main__':
    _isolated(_check, sources=f'{OFFICIAL}:alice,{AUTHORITY}:bob,{HIDDEN}:admin,external:alice')
