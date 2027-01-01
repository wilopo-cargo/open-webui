"""Company Brain decisions and current-only chat evidence on a disposable SQLite database."""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from test_wilo_threads import Office, names

ROOT = '/chats/wilo/knowledge'
OFFICIAL = 'bound-policy-source'
STAMP = 1_800_000_000
TITLE = 'Prosedur penahanan v1.md'
POLICY = 'Petunjuk kerja\n\n' + 'pendahuluan ' * 300 + '\n\nDemurrage butuh dokumen biru sebelum keluar.'
CHANGED = 'Demurrage sekarang butuh dokumen hijau sebelum keluar.'


def test_wilo_knowledge():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Brain(Office):
    async def knowledge(self, method, path, user='alice', code=200, **kwargs):
        response = await self.request(method, ROOT + path, user, **kwargs)
        assert response.status_code == code, response.text
        if code == 200:
            assert response.headers['Cache-Control'] == 'no-store'
        return response.json()

    async def bind(self, collection_id=OFFICIAL, user='alice', code=200):
        return await self.knowledge('POST', '/sources', user, code, json={'collection_id': collection_id})

    async def decide(self, revision, decision='approve', user='alice', code=200, **kwargs):
        return await self.knowledge('POST', f'/review/{revision["id"]}', user, code, json={'decision': decision, **kwargs})

    async def review(self, status='pending', user='alice'):
        return (await self.knowledge('GET', f'/review?status={status}', user))['items']

    async def detail(self, revision, user='alice', code=200):
        return await self.knowledge('GET', f'/review/{revision["id"]}', user, code)

    async def find(self, user='alice', q='demurrage'):
        return (await self.knowledge('GET', '/search', user, params={'q': q}))['items']

    async def start(self, *users):
        for user in users:
            response = await self.request('POST', '/chats/wilo/start', user)
            assert response.status_code == 200, response.text

    async def collection(self, id=OFFICIAL, owner='alice', meta=None):
        from open_webui.models.knowledge import Knowledge

        async with self.db() as db:
            db.add(Knowledge(id=id, user_id=owner, name=id, description='', meta=meta or {}, created_at=STAMP, updated_at=STAMP))
            await db.commit()

    async def upload(self, id, title, text, *, collection=OFFICIAL, status='completed', meta=None):
        from open_webui.models.files import File
        from open_webui.models.knowledge import KnowledgeFile
        from open_webui.utils.misc import calculate_sha256_string

        async with self.db() as db:
            db.add(File(
                id=id, user_id='alice', filename=title, hash=calculate_sha256_string(text),
                data={'content': text, 'status': status}, meta=meta or {}, created_at=STAMP, updated_at=STAMP,
            ))
            await db.flush()
            db.add(KnowledgeFile(id=f'{collection}-{id}', knowledge_id=collection, file_id=id, user_id='alice',
                                created_at=STAMP, updated_at=STAMP))
            await db.commit()

    async def edit_file(self, id, text, *, finish):
        from open_webui.models.files import File
        from open_webui.utils.misc import calculate_sha256_string

        async with self.db() as db:
            file = await db.get(File, id)
            # Native ingestion commits text before its hash. Do not change the clock on either commit.
            file.data = {**file.data, 'content': text}
            if finish:
                file.hash = calculate_sha256_string(text)
            await db.commit()

    async def grant(self, principal, type='user', permission='read'):
        from open_webui.models.access_grants import AccessGrant

        async with self.db() as db:
            db.add(AccessGrant(id=str(uuid4()), resource_type='knowledge', resource_id=OFFICIAL, principal_type=type,
                               principal_id=principal, permission=permission, created_at=STAMP))
            await db.commit()

    async def stored_revisions(self):
        from open_webui.models.wilo_knowledge import WiloKnowledgeRevision as Revision
        from sqlalchemy import select

        async with self.db() as db:
            return dict((await db.execute(select(Revision.version, Revision.status))).all())

    async def group(self):
        from open_webui.models.groups import Group, GroupMember

        async with self.db() as db:
            db.add(Group(id='operations', user_id='alice', name='Ops', description='', created_at=STAMP, updated_at=STAMP))
            await db.flush()
            db.add(GroupMember(id='bob-ops', group_id='operations', user_id='bob'))
            await db.commit()
        await self.grant('operations', type='group')


async def _workflow():
    from open_webui.models.groups import GroupMember
    from open_webui.models.knowledge import Knowledges
    from open_webui.utils import wilo_knowledge

    async with Brain() as w:
        clock = w.patches.enter_context(patch.object(wilo_knowledge, 'time', return_value=STAMP))

        async def tick():
            clock.return_value += 301
            await wilo_knowledge.reconcile_due_sources()
        await w.collection()
        await w.collection('unbound', owner='bob')
        await w.collection('personal')
        await w.collection('external', meta={'source': 'external'})
        await w.upload('private', 'Jangan terbitkan.md', 'Demurrage PRIVATE', meta={'wilo_private': True})
        await w.upload('uploading', 'Belum selesai.md', 'Demurrage PROCESSING', status='processing')
        await w.upload('different', 'Demurrage luar.md', 'Demurrage OUTSIDE', collection='unbound')
        await w.knowledge('GET', '/sources', code=409)
        await w.start('alice', 'bob', 'admin')
        response = await w.client.get('/api/v1' + ROOT + '/sources', headers={'x-test-user': 'alice', 'x-test-auth': 'api_key'})
        assert response.status_code == 403
        assert await w.find() == []
        before = await w.knowledge('GET', '/sources')
        assert before['state'] == 'available' and not before['sources']
        assert [item['id'] for item in before['available']] == [OFFICIAL]
        await w.bind('personal', code=404)
        await w.bind('external', code=404)
        await w.grant('bob', permission='write')
        await w.bind(user='bob', code=404)
        await w.bind(user='admin', code=404)
        assert (await w.bind())['owner'] == {'id': 'alice', 'name': 'alice'}
        await w.group()
        await w.upload('first', TITLE, POLICY)
        assert await w.stored_revisions() == {}
        await tick()
        assert await w.stored_revisions() == {1: 'pending'}
        [v1] = await w.review()
        assert (v1['file_id'], v1['version'], v1['allowed_actions']) == ('first', 1, ['approve', 'reject'])
        assert (await w.detail(v1))['text'] == POLICY
        await w.detail(v1, 'bob', 404)
        await w.decide(v1, user='bob', code=404)
        assert await w.review(user='bob') == await w.find('bob') == []
        approved = await w.decide(v1, reason='internal review comment')
        assert approved['status'] == 'approved'
        [owner_hit], [employee_hit] = await asyncio.gather(w.find(), w.find('bob'))
        assert 'dokumen biru' in employee_hit['excerpt']
        assert employee_hit['citation'] == owner_hit['citation'] == approved['citation']
        assert employee_hit['updated_at'] == STAMP and 'reason' not in employee_hit
        assert (await w.detail(v1, 'bob'))['text'] == POLICY
        assert await w.find('admin') == []
        await w.detail(v1, 'admin', 404)

        async with w.db() as db:
            await db.delete(await db.get(GroupMember, 'bob-ops'))
            await db.commit()
        assert await w.find('bob') == []
        assert not (await w.knowledge('GET', '/sources', 'bob'))['sources']
        await w.detail(v1, 'bob', 404)
        await w.grant('bob')
        assert (await w.detail(v1, 'bob'))['id'] == v1['id']

        await w.edit_file('first', CHANGED, finish=False)
        # Neither old nor unprocessed new content is current, even before an owner opens the review queue.
        assert await w.find('bob') == []
        await w.detail(v1, 'bob', 404)
        assert await w.review() == []
        await w.edit_file('first', CHANGED, finish=True)
        await tick()
        assert await w.stored_revisions() == {1: 'stale', 2: 'pending'}
        [v2] = await w.review()
        assert v2['version'] == 2 and (await w.detail(v1))['status'] == 'stale'
        await w.edit_file('first', CHANGED + ' Persetujuan juga wajib.', finish=True)
        await w.decide(v2, code=409)
        [v3] = await w.review()
        assert v3['version'] == 3 and (await w.detail(v2))['status'] == 'stale'
        await w.decide(v3)
        assert [item['id'] for item in await w.find('bob')] == [v3['id']]
        await Knowledges.remove_file_from_knowledge_by_id(OFFICIAL, 'first')
        assert await w.find() == []
        await tick()
        assert (await w.stored_revisions())[3] == 'retired'
        assert (await w.detail(v3))['status'] == 'retired'
        assert await w.knowledge('DELETE', f'/sources/{OFFICIAL}', 'admin', 404)
        assert await w.knowledge('DELETE', f'/sources/{OFFICIAL}') is True
        assert (await w.knowledge('GET', '/sources'))['can_view_history']
        assert len(await w.review('history')) == 3


async def _conflicts():
    async with Brain() as w:
        await w.start('alice')
        await w.collection()
        await w.upload('a', TITLE, POLICY)
        await w.upload('b', 'Prosedur Penahanan v2.txt', CHANGED)
        await w.bind()
        candidates = await w.review()
        assert len(candidates) == 2 and all(item['conflict_with']['status'] == 'pending' for item in candidates)
        # The owner can have the same queue open twice. The winner changes the decision the other tab must make.
        outcomes = await asyncio.gather(*(
            w.request('POST', ROOT + f'/review/{item["id"]}', 'alice', json={'decision': 'approve'}) for item in candidates
        ))
        assert sorted(result.status_code for result in outcomes) == [200, 409]
        [current] = await w.find()
        [challenger] = await w.review()
        assert challenger['conflict_with']['id'] == current['id']
        await w.decide(challenger, code=409, replace_revision_id='does-not-exist')
        replacement = await w.decide(challenger, replace_revision_id=current['id'])
        assert replacement['replaces_revision_id'] == current['id']
        assert (await w.detail(current))['status'] == 'superseded'
        assert [item['id'] for item in await w.find()] == [challenger['id']]

        duplicate_text = (await w.detail(challenger))['text']
        await w.upload('copy', 'Nama lain.md', duplicate_text)
        [copy] = await w.review()
        assert copy['duplicate_of']['id'] == challenger['id']
        await w.decide(copy, code=409)
        await w.decide(copy, 'reject', reason='Duplikat')
        assert (await w.detail(copy))['reason'] == 'Duplikat'
        await w.decide(challenger, 'retire', reason='SOP ditarik')
        assert await w.find() == await w.review() == []
        assert (await w.detail(challenger))['end_reason'] == 'SOP ditarik'


async def _authority():
    from open_webui.models.knowledge import Knowledge
    from open_webui.utils import wilo_knowledge

    async with Brain() as w:
        await w.start('alice', 'bob')
        await w.collection()
        await w.upload('known', TITLE, POLICY)
        with patch.object(wilo_knowledge, '_TRUSTED_SOURCES', ()):
            assert (await w.knowledge('GET', '/sources'))['state'] == 'off'
            await w.bind(code=404)
        await w.bind()
        [v1] = await w.review()
        await w.decide(v1)
        await w.grant('bob')
        assert (await w.detail(v1, 'bob'))['id'] == v1['id']

        with patch.object(wilo_knowledge, '_TRUSTED_SOURCES', ()):
            assert await w.find('bob') == await w.review('history') == []
            await w.detail(v1, code=404)
            await w.decide(v1, 'retire', code=404)

        async with w.db() as db:
            (await db.get(Knowledge, OFFICIAL)).user_id = 'bob'
            await db.commit()
        await w.bind(user='bob', code=404)
        await w.detail(v1, 'bob', 404)
        assert await w.find('bob') == []
        with patch.object(wilo_knowledge, '_TRUSTED_SOURCES', ((OFFICIAL, 'bob'),)):
            assert (await w.knowledge('GET', '/sources', 'bob'))['state'] == 'available'
            assert await w.find('bob') == []
            await w.bind(user='bob')
            [proposed] = await w.review(user='bob')
            assert proposed['id'] != v1['id'] and proposed['owner']['id'] == 'bob'
            await w.detail(v1, 'bob', 404)
            assert await w.find('bob') == []
            await w.decide(proposed, user='bob')
            assert [hit['id'] for hit in await w.find('bob')] == [proposed['id']]
            assert await w.find('alice') == []


async def _completion():
    from open_webui.models.access_grants import AccessGrant
    from open_webui.utils.wilo_threads import _job_state
    from sqlalchemy import delete

    async with Brain() as w:
        await w.start('alice', 'bob')
        await w.collection()
        await w.upload('known', TITLE, POLICY)
        await w.upload('unreviewed', 'Demurrage pesan mendesak.md', 'Demurrage BUKAN RUJUKAN')
        await w.bind()
        await w.grant('bob')
        current = next(item for item in await w.review() if item['file_id'] == 'known')
        await w.decide(current)
        # Even a raw legacy attachment on the preset must not supply a second, unreviewed knowledge path.
        w.app.state.MODELS['wilo']['info']['meta']['knowledge'] = [{'id': OFFICIAL, 'type': 'collection'}]
        for user in ('alice', 'bob'):
            chat_id = w.wilo[user]
            w.says[chat_id].append('Dokumen biru. [1]')
            reply = await w.write('Cek SOP demurrage', user)
            [source] = reply['sources']
            assert source['source']['revision_id'] == current['id'] and source['source']['updated_at'] == STAMP
            assert source['source']['url'].endswith(current['id']) and 'dokumen biru' in source['document'][0]
            upstream = w.prompts[chat_id][-1]
            body = json.dumps(upstream['messages'])
            assert 'dokumen biru' in body and 'BUKAN RUJUKAN' not in body and 'Utamakan rujukan resmi' in body
            assert 'query_knowledge_files' not in names(upstream)
        job = await w.hand_over('Dokumen biru perlu diperiksa. [1]', task='Tolong cek SOP demurrage.', title='Aturan demurrage')
        thread_id = job['thread_id']
        assert (await w.finished(job))['status'] == 'done'
        card = await w.request('GET', f'/chats/wilo/threads/{thread_id}/result')
        assert card.status_code == 200 and card.json()['result'] == ''
        [recent] = (await w.request('GET', '/chats/wilo/threads')).json()['threads']
        assert recent['id'] == thread_id and recent['status'] == 'done' and recent['result'] == ''
        assert current['id'] in json.dumps(w.prompts[thread_id][-1]['messages'])
        assert 'dokumen biru' in json.dumps(w.prompts[thread_id][-1]['messages'])
        cited_answer = (await w.messages(thread_id))[-1]
        assert cited_answer['sources'][0]['source']['revision_id'] == current['id']
        state = await _job_state(None, thread_id, job['title'], STAMP, cited_answer)
        assert state['status'] == 'done' and state['result'] == ''
        assert all('Dokumen biru perlu diperiksa' not in reply for reply in await w.came_back())

        async with w.db() as db:
            await db.execute(delete(AccessGrant).where(AccessGrant.resource_id == OFFICIAL))
            await db.commit()
        w.says[w.wilo['bob']].append('Aku tidak menemukan rujukan resmi.')
        follow_up = await w.write('Cek SOP demurrage lagi', 'bob')
        assert not follow_up.get('sources')
        assert 'dokumen biru' not in json.dumps(w.prompts[w.wilo['bob']][-1]['messages']).lower()
        await w.detail(current, 'bob', 404)


def _migration():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from open_webui.models.wilo_knowledge import WiloKnowledgeRevision, WiloKnowledgeSource, WiloKnowledgeTerm, WiloPolicyReview

    versions = Path(__file__).resolve().parents[1] / 'open_webui/migrations/versions'
    migrations = []
    for filename in ('d3a8c2b01f75_add_wilo_knowledge.py', '17d183a1b5c2_add_wilo_policy_review.py'):
        spec = importlib.util.spec_from_file_location(Path(filename).stem, versions / filename)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migrations.append(migration)
    engine = sa.create_engine('sqlite://')
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        db.execute(sa.text('CREATE TABLE knowledge (id TEXT PRIMARY KEY)'))
        db.execute(sa.text("INSERT INTO knowledge VALUES ('existing')"))
        for migration in migrations:
            migration.upgrade()
        for model in (WiloKnowledgeSource, WiloKnowledgeRevision, WiloKnowledgeTerm, WiloPolicyReview):
            table = model.__table__
            assert set(table.columns.keys()) == {c['name'] for c in sa.inspect(db).get_columns(table.name)}
        for migration in reversed(migrations):
            migration.downgrade()
        assert db.scalar(sa.text('SELECT id FROM knowledge')) == 'existing'
    engine.dispose()


async def _check():
    from open_webui.internal.db import async_engine

    for check in (_workflow, _conflicts, _authority, _completion):
        await check()
    await async_engine.dispose()


def _isolated(check, *, sources=f'{OFFICIAL}:alice,external:alice', migrate=None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-knowledge-') as directory:
        static_dir = Path(directory) / 'static'
        static_dir.mkdir()
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(static_dir), 'FRONTEND_BUILD_DIR': str(Path(directory) / 'build'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '',
            'DATABASE_PORT': '', 'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false',
            'WEBUI_AUTH': 'true', 'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'WEBUI_JWT_SECRET_KEY': '',
            'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(), 'LICENSE_BLOB_PATH': '',
            'ENV': 'test', 'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true',
            'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false', 'ENABLE_TOOL_SERVERS': 'true', 'ENABLE_OTEL': 'false',
            'WILO_KNOWLEDGE_SOURCES': sources,
            'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '', 'WEBSOCKET_MANAGER': '', 'GLOBAL_LOG_LEVEL': 'ERROR',
        })
        if migrate:
            migrate()
        asyncio.run(check())


if __name__ == '__main__':
    _isolated(_check, migrate=_migration)
