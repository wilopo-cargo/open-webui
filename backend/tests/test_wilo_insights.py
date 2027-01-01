"""The same shared evidence and work grants drive the mobile team view and the weekly brief."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def test_wilo_insights():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


async def _read(w, user):
    view = await w.blockers.blockers_view(user)
    return (await w.targets.team_activity(user, view)).get('insights')


async def _across_divisions():
    from open_webui.models.oauth_sessions import OAuthSessions
    from open_webui.utils import wilo_week
    from test_wilo_blockers import Floor
    from test_wilo_work import DAY, HOUR, SIGNED_IN, START

    async with Floor() as w:
        read = partial(_read, w)
        w.clock.set(START - HOUR)
        await OAuthSessions.create_session('carol', 'mcp:erp', SIGNED_IN)
        w.clock.set(START)
        await w.tool('dina', due_days=0, goal=90, period='month')
        await w.tool('eka', team='Contoh Group', due_days=1, goal=80, period='month')
        w.erp.assign(1, '101', START, 'Cek timbangan contoh')
        w.erp.assign(2, '101', START, 'Periksa kategori contoh')
        await w.check()
        first = 'Pengukuran ulang terlambat di pintu utara'
        second = 'Revisi invoice tertunda karena hasil ukur ulang belum masuk'
        assert (await w.share('alice', 1, first)).status_code == 200
        assert (await w.share('alice', 2, 'Menunggu bukti transfer')).status_code == 200
        # Same reason but different causes. Only the direct supervisor can even see these reports yet.
        assert not (await read('dina'))['patterns']
        assert not (await read('eka'))['decisions']
        assert await read('admin') is None and await read('alice') is None

        later = START + 4 * DAY
        w.erp.assign(3, '103', later, 'Ubah tagihan contoh')
        await w.check(later)
        assert (await w.share('carol', 3, second, 'missing_data')).status_code == 200
        assert not (await read('eka'))['patterns']  # Carol's supervisor has not answered yet.
        assert (await w.answer('gita', second, 'confirmed')).status_code == 200
        saved = await w.saved()
        data = await read('eka')
        [pattern] = data['patterns']
        assert pattern['topic'] == 'ukur ulang' and set(pattern['division_ids']) == {'fin', 'ops'}
        assert pattern['blocker_ids'] == [saved[first].id, saved[second].id]
        assert '1 laporan dalam 3 hari terakhir, 1 dalam 3 hari sebelumnya' in pattern['trend']
        assert '4 hari' in pattern['trend'] and 'apakah' in pattern['step'] and 'revisi invoice' in pattern['step']
        assert data['decisions'][0]['id'] == saved[first].id and 'lewat' in data['decisions'][0]['why']
        assert saved[second].id not in {row['id'] for row in data['decisions']}
        # A company leader sees parent and child scores, but never three copies of the same offending case.
        risks = {risk['team_id']: risk for risk in data['risks']}
        assert set(risks) == {'imp', 'fin'} and sum(r['count'] for r in risks.values()) == 3
        assert '90%' in risks['imp']['summary'] and '80%' in risks['fin']['summary']
        assert risks['fin']['summary'].startswith('Kalau')
        [example] = risks['fin']['examples']
        assert example['blocker_id'] == saved[second].id and example['url'].endswith('/task/3/detail')
        finance = await read('gita')
        assert not finance['decisions'] and finance['patterns'][0]['division_ids'] == ['fin']
        assert {risk['team_id'] for risk in finance['risks']} == {'fin'}
        assert not (await read('dina'))['patterns']
        with patch.object(wilo_week, 'week_note', AsyncMock(return_value=None)):
            brief = await wilo_week.week_brief(None, SimpleNamespace(id='eka'), 'chat', later, {})
        assert '2 laporan mirip soal ukur ulang' in brief and 'revisi invoice' in brief and '90%' in brief
        assert 'Batas jawaban sudah lewat' in brief and 'Tim saya' in brief
        assert not any(text in brief for text in ('pintu utara', 'timbangan contoh', 'alice', saved[first].id))

        item = (await w.items('alice'))['1']
        response = await w.request('POST', f'/chats/wilo/cases/{item.id}', 'dina', json={'why': 'Duplikat'})
        assert response.status_code == 200
        data = await read('eka')
        assert not data['patterns'] and item.id not in json.dumps(data) and saved[first].id not in json.dumps(data)
        await w.set_role('co', 'eka', 'member')
        assert await read('eka') is None


async def _history():
    from open_webui.models.config import Config
    from open_webui.utils import wilo_week
    from test_wilo_blockers import Floor
    from test_wilo_work import DAY, HOUR, START

    async with Floor() as w:
        read = partial(_read, w)
        # This vocabulary is not in any template. The same work title with different causes is not a match.
        for user, text in (
            ('alice', 'Menunggu stempel pabean'), ('bob', 'Stempel pabean belum datang'),
            ('alice', 'Revisi invoice karena dokumen pengiriman kurang'),
            ('bob', 'Revisi invoice karena dokumen pembayaran kurang'),
            ('alice', 'Hasil ukur ulang terlambat'),
            ('bob', 'Hasil ukur ulang salah'),
        ):
            assert (await w.call(user, reason='other', text=text))[0]['shared']
        assert (await w.answer('dina', 'Menunggu stempel pabean', 'resolved')).status_code == 200
        [pattern] = (await read('dina'))['patterns']
        assert pattern['topic'] == 'stempel pabean' and '1 masih terbuka' in pattern['trend']
        view = await w.blockers.blockers_view('dina')
        brief, _ = await wilo_week.week_summary('dina', view['rows'], START)
        assert '2 laporan mirip' in brief and 'stempel pabean' not in brief
        w.clock.set(START + 7 * DAY + HOUR)
        assert not (await read('dina'))['patterns']
        await Config.upsert({'wilo.blockers': False})
        assert not (await read('dina'))['decisions']
        await w.mode('shadow')
        assert await read('dina') is None


async def _freshness():
    from test_wilo_blockers import Floor
    from test_wilo_work import DAY, START

    async with Floor() as w:
        read = partial(_read, w)
        await w.tool('dina', due_days=0, goal=90, period='month')
        w.erp.assign(5, '101', START, 'Periksa invoice')
        await w.check()
        assert (await w.share('alice', 5, 'Menunggu bukti transfer')).status_code == 200
        assert (await w.answer('alice', 'Menunggu bukti transfer', 'resolved')).status_code == 200
        assert (await w.share('alice', 5, 'Bukti transfer belum datang')).status_code == 200
        data = await read('dina')
        assert not data['patterns'] and data['risks'][0]['examples'][0]['title'] == 'Periksa invoice'
        assert data['decisions'][0]['id'] == data['risks'][0]['examples'][0]['blocker_id']
        w.clock.set(START + DAY)  # No check after the deadline: do not call it late.
        data = await read('dina')
        assert data['unverified'] == 1 and not data['risks']
        await w.check()
        assert (await read('dina'))['risks'][0]['below']
        w.clock.set(START + 4 * DAY)  # A known late case can still be too stale to recommend as open.
        data = await read('dina')
        assert data['unverified'] == 1 and not data['risks'] and 'Periksa invoice' not in json.dumps(data)


async def _proposals():
    from test_wilo_numbers import Desk

    async with Desk() as w:
        read = partial(_read, w)
        result, _ = await w.target('gita', name='Laba kotor', team='Contoh Group', goal=1000, better='higher')
        assert result['waits_for_approval']
        [decision] = (await read('eka'))['decisions']
        assert decision['kind'] == 'number' and decision['id'] == (await w.saved())[0].id
        assert not (await read('gita'))['decisions']
        assert await w.numbers.answer_proposal('eka', decision['id'], 'confirmed')
        assert not (await read('eka'))['decisions']


async def _check():
    from open_webui.internal.db import async_engine

    try:
        await _across_divisions()
        await _history()
        await _freshness()
        await _proposals()
    finally:
        await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-insights-') as directory:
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
        asyncio.run(_check())
