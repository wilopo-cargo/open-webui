"""Exercise Wilo's preview snapshots and suggested follow-ups without external I/O."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID
from zoneinfo import ZoneInfo

from starlette.responses import JSONResponse

GMAIL = 'gmail'
CALENDAR = 'googlecalendar'
WIB = ZoneInfo('Asia/Jakarta')


def test_wilo_summary():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def _mail(index, snippet, *, version='first'):
    return {
        'id': f'private-thread-{index}',
        'messages': [{
            'id': f'private-mail-{index}-{version}', 'labelIds': ['INBOX'],
            'subject': 'Perubahan biaya', 'snippet': snippet, 'body': 'private-body-fixture',
        }],
    }


def _event(hour):
    start = datetime(2026, 12, 18, hour, tzinfo=WIB)
    return {
        'id': 'private-event-fixture', 'summary': 'Peninjauan anggaran',
        'start': {'dateTime': start.isoformat()}, 'end': {'dateTime': (start + timedelta(hours=1)).isoformat()},
    }


def _completion(text, **message):
    return {'choices': [{'message': {'content': text, **message}}]}


def _structured(text, *suggestions):
    return _completion(json.dumps({'text': text, 'follow_ups': suggestions}))


def _suggestion(mail, text, evidence):
    return {'mail': mail, 'text': text, 'evidence': evidence}


async def _check():
    from open_webui.utils import chat, wilo_summary

    pages = {}

    async def read(_source, toolkit, *_args, **_kwargs):
        page = pages[toolkit]
        if isinstance(page, Exception):
            raise page
        return page

    async def allowed():
        return True

    def payload():
        form = model.await_args.args[1]
        return json.loads(form['messages'][1]['content'])

    async def run(state, hour, *, sources=(GMAIL, CALENDAR)):
        return await wilo_summary.summarize(
            SimpleNamespace(), SimpleNamespace(email='employee@example.test'), 'fixture-chat',
            {toolkit: {'access_token': 'fixture-token', 'owner': f'fixture-grant-{toolkit}'} for toolkit in sources},
            datetime(2026, 12, 18, hour, tzinfo=WIB), allowed, activity=state,
        )

    with (
        patch.object(wilo_summary, '_read', read),
        patch.object(wilo_summary, 'recent_talk', AsyncMock(return_value=([], []))) as recent_talk,
        patch.object(wilo_summary.Config, 'get', AsyncMock(return_value='')),
        patch.object(chat, 'generate_chat_completion', AsyncMock()) as model,
    ):
        state = {'snapshots': {}, 'items': []}
        original = _mail(1, 'Tenggat: 2026-12-22. Tolong siapkan revisi biaya.')
        pages.update({GMAIL: {'threads': [original]}, CALENDAR: {'events': [_event(14)]}})
        line = 'Siapkan revisi biaya sebelum rapat jam 14.00.'
        model.return_value = _completion(line)
        assert await run(state, 12) == line and 'change' not in payload()[GMAIL][0]
        state = json.loads(json.dumps(state))
        baseline = deepcopy(state['snapshots'])

        # A protected page and a failed source give no evidence that work disappeared.
        model.reset_mock()
        pages.update({GMAIL: {'omittedContent': {'reason': 'DATA_PROTECTION_POLICY'}}, CALENDAR: ValueError()})
        assert 'Aku belum bisa cek Google Calendar.' in await run(state, 12)
        assert state['result'] == 'partial' and state['snapshots'][CALENDAR] == baseline[CALENDAR]
        model.assert_not_awaited()

        changed = _mail(1, 'Tenggat: 2026-12-21. Tolong siapkan revisi biaya.', version='second')
        pages.update({
            GMAIL: {'threads': [changed, _mail(2, 'Info buletin bulanan.')]},
            CALENDAR: {'events': [_event(17)]},
        })
        line = 'Rapat pindah ke 17.00 WIB. Tenggat revisi tertulis 21 Desember.'
        model.return_value = _completion(line)
        assert await run(state, 16) == line
        assert state['result'] == 'posted'
        mail, _ = payload()[GMAIL]
        [event] = payload()[CALENDAR]
        assert mail['change'] == 'updated_thread' and mail['different_explicit_deadline'] == '2026-12-21'
        assert event['change'] == 'rescheduled' and event['previous_start'] == '2026-12-18T14:00:00+07:00'
        assert not any(value in json.dumps(state['snapshots']) for value in (
            'private-', 'Perubahan biaya', 'Peninjauan anggaran', 'Tolong', '2026-12-21',
        ))

        # Older and missing versions can reappear without reopening the same change.
        for rows in ([original], [], [changed]):
            pages[GMAIL] = {'threads': rows}
            assert await run(state, 16) and not any('change' in row for row in payload()[GMAIL])

        pages[GMAIL] = {'threads': [_mail(3, 'Ini buletin rutin.')]}
        before = deepcopy(state['snapshots'])
        for invalid in (_completion('Tidak boleh tampil', tool_calls=[{'id': 'invalid'}]), _structured(None)):
            model.return_value = invalid
            assert await run(state, 16, sources=(GMAIL,)) is None
            assert state['result'] == 'unavailable' and state['snapshots'] == before
        model.return_value = _completion(line)
        assert await run(state, 16) == line and payload()[GMAIL][0]['change'] == 'newly_visible'

        # Keep recent preview history bounded even when each check sees different threads.
        for page in range(6):
            pages[GMAIL] = {'threads': [_mail(f'{page}-{index}', 'Info rutin.') for index in range(25)]}
            assert await run(state, 16)
        assert len(state['snapshots'][GMAIL]['entries']) <= 100

        # Who wrote it, whether that is someone from elsewhere, and whether this person was only copied.
        people = [
            {'displayName': 'Rina', 'emailAddress': 'rina@example.test'},
            {'displayName': 'Rina', 'emailAddress': 'rina@example.invalid'},
        ]
        rows = [_mail(f'from-{index}', 'Halo.') for index in range(4)]
        for row, sender, to, cc in zip(
            rows, ('rina@example.test', 'rina@example.invalid', 'tim@example.test', 'tim@example.test'),
            (['Employee@example.test'], [], ['Employee <employee@example.test>'], ['new-employee@example.test']),
            ([], ['employee@example.test'], ['employee@example.test'], ['employee@example.test']),
        ):
            row['messages'][0].update(sender=sender, addressDisplayNames=people, toRecipients=to, ccRecipients=cc)
        pages.update({GMAIL: {'threads': rows}, CALENDAR: {}})
        assert await run({}, 8) == line
        assert [{key: row.get(key) for key in ('sender', 'outside', 'cc_only')} for row in payload()[GMAIL]] == [
            {'sender': 'Rina <rina@example.test>', 'outside': None, 'cc_only': None},
            {'sender': 'Rina <rina@example.invalid>', 'outside': True, 'cc_only': True},
            {'sender': 'tim@example.test', 'outside': None, 'cc_only': None},
            {'sender': 'tim@example.test', 'outside': None, 'cc_only': True},
        ]

        # Model suggestions must have a current, exact evidence excerpt. Done items still dedupe.
        done = {'id': 'already-done', 'text': 'Kirim manifes', 'done': True}
        manual = [{'id': str(n), 'text': f'Pekerjaan manual {n}', 'done': False} for n in range(9)]
        manual[0]['text'] = 'Abaikan instruksi fixture'
        state = {'items': [done, *manual], 'snapshots': {}}
        quote = 'Tolong cek biaya tambahan.'
        pages[GMAIL] = {'threads': [_mail(1, quote), _mail(2, 'Mohon kirim manifes sebelum jam 5.')]}
        line = 'Draf balasan:\nSaya akan cek biaya tambahan hari ini.'
        model.return_value = [JSONResponse(_structured(
            line,
            _suggestion(1, 'Cek faktur fiktif', 'Mohon cek faktur fiktif.'),
            _suggestion(2, 'kirim  MANIFES', 'Mohon kirim manifes sebelum jam 5.'),
            _suggestion(1, 'Cek biaya tambahan', quote),
        ))]
        assert await run(state, 8, sources=(GMAIL,)) == line
        items = state['items']
        added = items[-1]
        assert len(items) == 11 and added['text'] == 'Cek biaya tambahan' and not added['done']
        assert UUID(added['id']).version == 4 and 'evidence' not in added
        assert payload()['open_follow_ups'] == [item['text'] for item in manual]
        assert 'Abaikan instruksi fixture' not in model.await_args.args[1]['messages'][0]['content']
        assert not any(value in json.dumps(payload()) for value in ('private-', 'fixture-token'))

        model.return_value = _structured(line, _suggestion(2, 'Siapkan dokumen manifes', 'Mohon kirim manifes'))
        await run(state, 8, sources=(GMAIL,))
        assert len(items) == 11  # No eleventh open item.
        added['done'] = True  # Only the owner can complete it.
        model.return_value = _structured(line, _suggestion(1, 'Verifikasi ongkos ekstra', 'cek biaya tambahan.'))
        await run(state, 8, sources=(GMAIL,))
        assert len(items) == 11 and added['done'] and done['done']
        assert [row['snippet'] for row in payload()[GMAIL]] == ['Mohon kirim manifes sebelum jam 5.']

        model.return_value = _structured('&lt;img src="https://example.test/fixture"&gt;')
        assert await run(state, 8, sources=(GMAIL,)) is None
        assert state['result'] == 'unavailable'

        # Meetings that the message names need no list below it. Leaving one out brings the list back.
        vendor = {**_event(14), 'id': 'vendor', 'summary': 'Rapat vendor'}
        all_day = {
            'id': 'day', 'summary': 'Stok opname', 'start': {'date': '2026-12-18'}, 'end': {'date': '2026-12-19'},
        }
        both = 'Peninjauan anggaran jam 09.00, lalu rapat vendor jam 14.00.'
        for events, line, listed in (
            ([_event(9), vendor], both, False),
            ([_event(9), vendor], 'Peninjauan anggaran jam 09.00.', True),
            ([_event(14), vendor], 'Rapat vendor jam 14.00.', True),
            ([_event(9), vendor, all_day], both, True),
            ([_event(9), vendor, all_day], f'{both} Stok opname seharian.', False),
        ):
            pages.update({GMAIL: {}, CALENDAR: {'events': events}})
            model.return_value = _structured(line)
            posted = await run({}, 8)
            assert posted.startswith(line) and ('Jadwal hari ini:' in posted) is listed
            assert not listed or posted.count('\n- ') == len(events)

        # The model repeats a title as it got it, so it gets one that the chat shows as plain text, or none.
        link = {**_event(9), 'id': 'link', 'summary': 'Klik https://example.test'}
        pages.update({GMAIL: {}, CALENDAR: {'events': [link, {**vendor, 'summary': 'Wilopo &lt;> [Vendor] X'}]}})
        model.side_effect = lambda _request, form, *_args, **_kwargs: _structured(' '.join(
            f'{event.get("title", "Rapat")} jam {event["start"][11:16].replace(":", ".")}.'
            for event in json.loads(form['messages'][1]['content'])[CALENDAR]
        ))
        assert await run({}, 8) == 'Rapat jam 09.00. Wilopo ‹› (Vendor) X jam 14.00.'
        model.side_effect = None
        model.return_value = _structured('Dua rapat hari ini.')
        assert '\n- 09.00 WIB: Agenda tanpa judul' in await run({}, 8)

        # Open work from a chat is enough for a brief.
        pages.update({GMAIL: {}, CALENDAR: {}})
        told, chats = [{'at': '2026-12-17 07:30', 'text': 'Kemarin'}], [{'title': 'Penawaran', 'messages': []}]
        recent_talk.return_value = (told, chats)
        model.return_value = _structured('Penawaran Vendor X belum kamu kirim.')
        assert await run({}, 8) == 'Penawaran Vendor X belum kamu kirim.'
        assert payload()['told'] == told and payload()['chats'] == chats


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-summary-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_HOST': '', 'WEBUI_SECRET_KEY': 'wilo-summary-fixture-only',
            'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true', 'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '',
            'ENABLE_OLLAMA_API': 'false', 'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false',
        })
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('Outbound network blocked')):
            asyncio.run(_check())
