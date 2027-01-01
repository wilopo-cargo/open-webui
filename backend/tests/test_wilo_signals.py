"""Exercise saved answers, current permissions and voluntary aggregate reporting in an isolated application."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_wilo_knowledge import Brain, OFFICIAL, TITLE

PEOPLE = ('alice', 'bob', 'admin')
QUESTION = 'Menurut SOP, dokumen apa yang diperlukan untuk demurrage?'
GAP = 'Apa kebijakan cuti saat hari pengganti?'


def test_wilo_policy_signals():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def setup(w):
    await w.start(*PEOPLE)
    await w.collection()
    await w.upload('policy', TITLE, 'Demurrage memerlukan dokumen biru sebelum keluar.')
    await w.bind()
    [first] = await w.review()
    await w.decide(first)
    await w.grant('bob')
    await w.grant('admin')


async def _check():
    from open_webui.internal.db import async_engine
    from open_webui.models.access_grants import AccessGrant
    from open_webui.models.wilo_signals import WiloPolicyCheck as Check
    from open_webui.utils import wilo_signals as signals
    from sqlalchemy import delete, select, update

    async with Brain() as w:
        await setup(w)
        push = AsyncMock()
        w.patches.enter_context(patch.object(signals, 'send_native_push', push))

        async def assess(app, user, chat_id, data):
            assert chat_id == w.wilo[user.id]
            if data['question'] == QUESTION:
                assert 'dokumen biru' in data['clauses'][0]['rule']
                return signals._Assessment(
                    verdict='supported' if 'biru' in data['reply'] else 'contradicted',
                    category='shipping', topic='Dokumen', clause=1,
                )
            return signals._Assessment(verdict='gap', topic=GAP, category='leave', collection_id=OFFICIAL,
                                       same_gap=next(iter(data['earlier_gaps']), None))

        w.patches.enter_context(patch.object(signals, '_review', assess))

        async def view(user='alice'):
            return await w.knowledge('GET', '/signals', user)

        async def consent(user, enabled=True):
            await w.knowledge('PUT', '/signals/statistics', user, json={'enabled': enabled})

        async def read(answer):
            async with w.db() as db:
                return await db.scalar(select(Check).where(Check.answer_id == answer))

        async def ask(user, text, answer='Coba tanyakan kepada pemilik SOP.', *, process=True):
            chat_id = w.wilo[user]
            w.says[chat_id].append(answer)
            reply = await w.write(text, user)
            row = await w.until(lambda: read(reply['id']), bool)
            if process:
                await signals.check_policy_answers(w.app)
                row = await read(reply['id'])
                assert row and row.verdict, (reply['id'], row and row.attempts)
            return row

        assert not (await view('bob'))['share_statistics']
        first = await ask('bob', GAP)
        assert not (await view('bob'))['private']
        # Another event for the same saved turn is not a second question.
        await signals.queue_check('bob', {
            'chat_id': w.wilo['bob'], 'message_id': first.answer_id,
            'wilo_policy_candidate': signals.candidate(GAP, []),
        })
        assert not (await view('bob'))['private']
        await ask('bob', 'Apa aturan izin hari pengganti?')
        [draft] = (await view('bob'))['private']
        assert draft['count'] == 2 and draft['topic'] == GAP
        assert not (await view())['inbox'] and not (await view('admin'))['private']
        assert push.await_args.args[0] == 'bob' and push.await_args.kwargs['target']['id'] == draft['id']
        path = '/signals/gaps/' + draft['id'] + '/share'
        form = dict(owner_id='alice', collection_id=OFFICIAL, count=2, consent=True,
                    question='Apakah cuti bisa dipindahkan ke hari kerja lain?')
        await w.knowledge('POST', path, 'admin', 404, json=form)
        await w.knowledge('POST', path, 'bob', 422, json={**form, 'consent': False})
        await w.knowledge('POST', path, 'bob', 409, json={**form, 'owner_id': 'admin'})
        await w.knowledge('POST', path, 'bob', 409, json={**form, 'count': 3})
        await w.knowledge('POST', path, 'bob', 400, json={**form, 'question': 'Hubungi 081234567890'})
        assert not (await view())['inbox']
        await w.knowledge('POST', path, 'bob', json=form)
        assert not (await view('bob'))['private']
        [shared] = (await view())['inbox']
        assert shared['question'] == form['question'] and shared['count'] == 2
        assert 'bob' not in json.dumps(shared) and GAP not in json.dumps(shared)
        assert push.await_args.args[0] == 'alice' and push.await_args.kwargs['target']['id'] == shared['id']
        close = f'/signals/gaps/{shared["id"]}/close'
        await w.knowledge('POST', close, 'admin', 404)
        await w.knowledge('POST', close)
        assert not (await view())['inbox']

        for user in PEOPLE:
            await consent(user)
            await ask(user, QUESTION, 'Surat hijau.' if user == 'admin' else 'Dokumen biru.')
            if user != 'admin':
                assert not (await view())['reports']
        [report] = (await view())['reports']
        assert report['consistency'] == dict(compared=1, aligned=0, divergent=1, uncertain=0, people=3)
        assert 'bob' not in json.dumps(report) and 'hijau' not in json.dumps(report)
        assert not (await view('bob'))['reports']
        await consent('admin', False)
        assert not (await view())['reports']
        await consent('admin')
        assert not (await view())['reports']
        await ask('admin', QUESTION, 'Harus biru.')
        [report] = (await view())['reports']
        assert report['consistency']['aligned'] == 1

        # Different access, despite an identical answer, must not complete an otherwise eligible group.
        await w.collection('external')
        await w.bind('external')
        await consent('alice', False)
        await consent('alice')
        await ask('alice', QUESTION, 'Dokumen biru.')
        assert not (await view())['reports']
        # Retry after a transient failure; never run the model after a revoke or retain an unreviewable pair.
        due = await ask('bob', GAP, process=False)
        with patch.object(signals, '_review', AsyncMock(side_effect=TimeoutError)) as failed:
            await signals.check_policy_answers(w.app)
            await signals.check_policy_answers(w.app)
            assert failed.await_count == 1
        async with w.db() as db:
            await db.execute(delete(AccessGrant).where(AccessGrant.principal_id == 'bob'))
            await db.execute(update(Check).where(Check.id == due.id).values(next_check_at=1))
            await db.commit()
        with patch.object(signals, '_review', AsyncMock()) as revoked:
            await signals.check_policy_answers(w.app)
            revoked.assert_not_awaited()
        assert not await read(due.answer_id)
        assert not (await view('bob'))['enabled']
        # Removing Wilo is also a withdrawal, even if the account still exists.
        assert await w.chats.delete_chat_by_id_and_user_id(w.wilo['bob'], 'bob')
        async with w.db() as db:
            assert not await db.scalar(select(Check.id).where(Check.user_id == 'bob'))
            assert await db.scalar(select(Check.id).where(Check.user_id == 'alice'))
            await db.execute(update(Check).values(asked_at=1))
            await signals.cleanup_policy_checks(db)
            assert not await db.scalar(select(Check.id))
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='wilo-signals-') as temp:
        Path(temp, 'static').mkdir()
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': temp, 'STATIC_DIR': f'{temp}/static', 'FRONTEND_BUILD_DIR': f'{temp}/build',
            'DATABASE_URL': f'sqlite:///{temp}/signals.db', 'DATABASE_SCHEMA': 'main', 'DATABASE_TYPE': '',
            'DATABASE_USER': '', 'DATABASE_PASSWORD': '', 'DATABASE_HOST': '', 'DATABASE_PORT': '',
            'DATABASE_NAME': '', 'DATABASE_ENABLE_IAM_TOKEN_AUTH': 'false', 'WEBUI_AUTH': 'true',
            'WEBUI_SECRET_KEY': os.urandom(32).hex(), 'OAUTH_SESSION_TOKEN_ENCRYPTION_KEY': os.urandom(32).hex(),
            'WEBUI_JWT_SECRET_KEY': '', 'LICENSE_BLOB_PATH': '', 'ENV': 'test', 'OFFLINE_MODE': 'true',
            'USE_SLIM_DOCKER': 'true', 'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false',
            'ENABLE_TOOL_SERVERS': 'true', 'ENABLE_OTEL': 'false', 'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '',
            'WEBSOCKET_MANAGER': '', 'GLOBAL_LOG_LEVEL': 'ERROR', 'WILO_KNOWLEDGE_SOURCES': f'{OFFICIAL}:alice,external:alice',
        })
        asyncio.run(_check())
