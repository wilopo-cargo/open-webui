"""New email during the day: when Wilo speaks up, what it then says, and when it stays quiet."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_work import DAY, HOUR, NS, START, WIB, World  # noqa: E402

MINUTE = timedelta(minutes=1)
TICK = 10 * MINUTE  # Between two checks.
BOTH = {'config': {'function_name_filter_list': 'search_threads,get_thread'}}


def test_wilo_alerts():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


class Inbox(World):
    """Alice and Bob had their first brief and connected Google. The model answers what a test wrote down for it."""

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.models.chats import _wilo_chat_id
        from open_webui.utils import chat, session_records, wilo, wilo_alerts, wilo_summary, wilo_urgent

        self.alerts, self.urgent, self.chat_of = wilo_alerts, wilo_urgent, _wilo_chat_id
        self.mail, self.events = {'alice': [], 'bob': []}, {'alice': [], 'bob': []}
        self.google = {
            user: {name: {'access_token': user, 'client_id': name, 'owner': f'{user}-{name}'}
                   for name in ('gmail', 'googlecalendar')}
            for user in ('alice', 'bob')
        }
        self.down, self.asks, self.allowed, self.changes = set(), False, BOTH, {}  # What happens while the model thinks.
        self.reads, self.asked, self.answers, self.about = [], [], {}, {'alice'}
        self.kinds = {
            wilo_alerts._JUDGE: 'judge', wilo_alerts._WRITE: 'write', wilo_alerts._PLAN: 'plan', wilo_alerts._PLANNED: 'planned',
        }

        async def read(source, toolkit, args, *, tool=None, event_caller=None):
            user = source['access_token']
            self.reads.append((user, tool or toolkit, args))
            if (tool or toolkit) in self.down or 'today' in self.down and 'newer_than' in args.get('query', ''):
                raise ValueError('Rahasia')
            if tool:
                if self.asks:
                    raise wilo.GoogleAsks
                [thread] = [row for row in self.mail[user] if row['id'] == args['threadId']]
                return thread
            if toolkit == 'googlecalendar':
                return {'events': self.events[user]}
            after = int(re.search(r'after:(\d+)', args['query'])[1]) if 'after:' in args['query'] else 0
            return {'threads': [
                {**row, 'messages': [{k: v for k, v in row['messages'][-1].items() if k != 'plaintextBody'}]}
                for row in self.mail[user] if row['at'] >= after
            ]}

        async def model(_request, form, user, *, bypass_system_prompt, task, task_chat_id):
            assert bypass_system_prompt and task == 'wilo' and task_chat_id == self.chat_of(user.id) and form.keys() == {
                'model', 'stream', 'messages',
            }  # No tools.
            system, payload = (message['content'] for message in form['messages'])
            [kind] = [kind for rules, kind in self.kinds.items() if rules in system]
            self.asked.append((user.id, kind, json.loads(payload)))
            if change := self.changes.get(kind):
                await change()
            nothing = {'judge': {'now': []}, 'plan': {'checks': []}}.get(kind)
            answer = self.answers.get(kind, nothing) if user.id in self.about else nothing
            if isinstance(answer, Exception):
                raise answer
            if not isinstance(answer, (dict, str)) or 'error' in answer:
                return answer
            text = answer if isinstance(answer, str) else json.dumps(answer)
            return {'choices': [{'message': {'content': text}}]}

        async def connections(_request, user, _model, *, timeout):
            return dict(self.google[user.id])

        async def eligible(_user, _model, toolkits):
            assert toolkits == ('gmail',)
            return {'gmail': self.allowed}

        for target, name, value in (
            (wilo_alerts, 'datetime', self.clock.datetime()), (wilo_urgent, 'datetime', self.clock.datetime()),
            (wilo_alerts, '_owner_model', wilo._owner_model), (wilo_alerts, 'wilo_connections', connections),
            (wilo_alerts, '_eligible_servers', eligible), (wilo_alerts, '_read', read), (wilo_summary, '_read', read),
            (chat, 'generate_chat_completion', model),
            (session_records, 'time', SimpleNamespace(time=self.clock.time)),  # Or a message from this clock is from the future.
        ):
            self.patches.enter_context(patch.object(target, name, value))
        for user in ('alice', 'bob'):
            await self.edit(user, meta=lambda meta: {
                key: value for key, value in meta.items() if key != 'wilo_first_brief_pending'
            })
        await self.switch(True)
        return self

    async def switch(self, on):
        saved = (await self.request('GET', '/configs/wilo/targets', 'admin')).json()
        saved.pop('uncounted')
        response = await self.request('POST', '/configs/wilo/targets', 'admin', json={**saved, 'alerts': on})
        assert response.status_code == 200 and response.json()['alerts'] is on, response.text

    def gets(self, subject, user='alice', *, id=None, sender='rina@example.test', body='Isi lengkapnya.', **about):
        """An email that comes in now. The same id again is a reply in that thread."""
        thread = next((row for row in self.mail[user] if row['id'] == id), None)
        if not thread:
            thread = {'id': id or f'{len(self.mail[user]) + 1:016x}', 'messages': []}
            self.mail[user].insert(0, thread)
        thread['at'] = int(self.clock.time())
        thread['messages'].append({
            'id': f'{thread["id"]}-{len(thread["messages"])}', 'labelIds': ['INBOX'], 'sender': sender, 'subject': subject,
            'snippet': f'Cuplikan {subject}', 'plaintextBody': body, 'toRecipients': [f'{user}@example.test'], **about,
        })
        return thread['id']

    def meets(self, start, title='Rapat', hours=1, guests=2, **about):
        self.events['alice'].append({
            'id': title, 'summary': title, 'start': {'dateTime': start.isoformat()},
            'end': {'dateTime': (start + timedelta(hours=hours)).isoformat()},
            'attendees': [{'email': f'{name}@example.test'} for name in ('alice', 'bob', 'carol')[:guests]], **about,
        })

    async def look(self, at=None, user='alice', **answers):
        """Let the scheduler look now. Returns what it added to this person's chat."""
        if at:
            self.clock.set(at)
        self.answers = answers
        self.asked.clear()
        self.reads.clear()
        before = await self.messages(user)
        await self.alerts.check_new_mail(self.app)
        return [text for id, text in (await self.messages(user)).items() if id not in before]

    def saw(self, kind, user='alice'):
        [payload] = [payload for asked, name, payload in self.asked if (asked, name) == (user, kind)]
        return payload

    async def messages(self, user='alice'):
        from open_webui.models.chat_messages import ChatMessages

        rows = await ChatMessages.get_messages_map_by_chat_id(self.chat_of(user))
        return {id: message['content'] for id, message in rows.items()}

    async def edit(self, user='alice', **values):
        from open_webui.models.chats import Chat

        async with self.db() as db:
            chat = await db.get(Chat, self.chat_of(user))
            for key, value in values.items():
                setattr(chat, key, value(getattr(chat, key)) if callable(value) else value)
            await db.commit()
            return chat.meta

    async def seen(self, user='alice'):
        return (await self.edit(user)).get('wilo_activity', {})


def pick(*numbers):
    return {'now': [*numbers], 'wanted': []}


NOW = {'judge': pick(1), 'write': {'text': 'Rina nunggu persetujuan kamu sebelum jam 15.00.', 'reply': None}}


async def _check_message():
    """One switch for everyone, one message per email, and only to the person who got it."""
    async with Inbox() as w:
        w.meets(START + 4 * HOUR, 'Rapat vendor')
        budget = w.gets('Budget [Januari]', body='Tolong setujui sebelum jam 15.00.', attachments=[{'filename': 'Budget.xlsx'}])
        w.gets('Buletin', user='bob')
        with patch.object(w.alerts, 'notify', AsyncMock(wraps=w.alerts.notify)) as notify:
            [text] = await w.look(judge=pick(1), write={
                'text': 'Rina nunggu persetujuan kamu sebelum jam 15.00.', 'reply': 'Halo Rina,\n\nAku setuju.',
            })
        [shown] = notify.await_args_list
        assert shown.args[0] == 'alice' and shown.args[1] in await w.messages()
        assert text == (
            'Rina nunggu persetujuan kamu sebelum jam 15.00.\n\nDraf balasannya:\n\n> Halo Rina,\n>\n> Aku setuju.\n\n'
            f'Emailnya: [Budget (Januari)](https://mail.google.com/mail/?authuser=alice%40example.test#all/{budget})'
        ), text
        # Everyone was looked at without switching anything on, and nobody saw someone else's email.
        assert 'Budget' in str(w.saw('judge')) and 'Buletin' in str(w.saw('judge', 'bob'))
        assert 'Buletin' not in str(w.saw('judge')) and len(await w.messages('bob')) == 1
        # The writer gets the whole email and the meetings, and nothing else that an email could make it repeat.
        written = w.saw('write')
        assert written.keys() == {'date', 'time', 'next_brief', 'employee', 'googlecalendar', 'mail'}
        assert w.saw('judge').keys() == written.keys() - {'mail'} | {'told', 'notes', 'items'}
        assert [event['title'] for event in written['googlecalendar']] == ['Rapat vendor']
        assert written['mail'][0]['messages'] == [
            {'sender': 'rina@example.test', 'date': '', 'text': 'Tolong setujui sebelum jam 15.00.', 'attachments': ['Budget.xlsx']}
        ] and 'wanted' not in written['mail'][0]
        # It also reaches the inbox, for whoever works in another chat.
        from open_webui.models.notifications import Notification
        from sqlalchemy import select

        async with w.db() as db:
            [mention] = list(await db.scalars(select(Notification)))
        assert (mention.user_id, mention.event_type, mention.resource_id) == ('alice', 'chat.mentioned', w.chat_of('alice'))

        # The same email is never judged again. A reply to it is.
        assert await w.look(START + TICK, **NOW) == [] and not w.asked
        w.clock.set(START + 2 * TICK)
        w.gets('Re: Budget', id=budget)
        assert len(await w.look(**NOW)) == 1
        [item] = w.saw('judge')['items']
        assert item['no'] == 1 and item['change'] == 'updated_thread' and 'nunggu persetujuan' in str(w.saw('judge')['told'])

    async with Inbox() as w:
        # What the morning brief already read is no news at 08.00, and only new email is asked for after that.
        from open_webui.utils.wilo_summary import summarize

        brief = {'text': 'Pagi!', 'follow_ups': []}
        w.gets('Dari semalam')
        morning = (START + DAY).replace(hour=7, minute=30)
        w.clock.set(morning)
        activity = {}
        with patch('open_webui.utils.chat.generate_chat_completion', AsyncMock(return_value={
            'choices': [{'message': {'content': json.dumps(brief)}}],
        })):
            await summarize(None, SimpleNamespace(id='alice', email='alice@example.test'), w.chat_of('alice'),
                            w.google['alice'], morning, AsyncMock(return_value=True), activity=activity)
        due = int((morning + 2 * DAY).timestamp()) * NS
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': activity}, wilo_next_brief_at=due)
        assert await w.look(morning + 30 * MINUTE, **NOW) == [] and 'judge' not in [kind for _, kind, _ in w.asked]
        w.clock.set(morning + HOUR)
        w.gets('Baru masuk')
        assert len(await w.look(**NOW)) == 1 and [item['subject'] for item in w.saw('judge')['items']] == ['Baru masuk']
        await w.look(morning + HOUR + TICK)
        [(query, size)] = [(args['query'], args['pageSize']) for user, name, args in w.reads if (user, name) == ('alice', 'gmail')]
        after = int((morning + HOUR - 15 * MINUTE).timestamp())
        assert size == 50
        assert query == f'in:inbox after:{after} -category:promotions -category:social -category:forums'
        # The next brief still knows what changed since the last one, also when a check saw it first.
        w.clock.set(morning + 2 * HOUR)
        w.gets('Tenggat maju', id=w.mail['alice'][-1]['id'])
        assert await w.look() == [] and w.saw('judge')
        activity = await w.seen()
        with patch('open_webui.utils.chat.generate_chat_completion', AsyncMock(return_value={
            'choices': [{'message': {'content': json.dumps(brief)}}],
        })) as model:
            await summarize(None, SimpleNamespace(id='alice', email='alice@example.test'), w.chat_of('alice'),
                            w.google['alice'], morning + DAY, AsyncMock(return_value=True), activity=activity)
        listed = {row['subject']: row.get('change') for row in json.loads(model.await_args.args[1]['messages'][1]['content'])['gmail']}
        assert listed == {'Tenggat maju': 'updated_thread', 'Baru masuk': 'newly_visible'} and 'checked' not in activity


        # After days without a look it goes back one day, like the brief.
        await w.edit(wilo_next_brief_at=int((morning + 9 * DAY).timestamp()) * NS)
        await w.look(morning + 5 * DAY + HOUR)
        [query] = [args['query'] for user, name, args in w.reads if (user, name) == ('alice', 'gmail')]
        assert f'after:{int((morning + 4 * DAY + 45 * MINUTE).timestamp())} ' in query


async def _check_times():
    """In working hours, every ten minutes, at most three times a day, and never during a meeting."""
    monday = datetime(2027, 1, 11, 8, 0, tzinfo=WIB)
    async with Inbox() as w:
        far = int((START + 30 * DAY).timestamp()) * NS
        for user in ('alice', 'bob'):
            await w.edit(user, wilo_next_brief_at=far)
        from open_webui.models.config import Config

        await Config.upsert({'wilo.holidays': [monday.date().isoformat()]})
        for at in (START.replace(hour=7, minute=59), START.replace(hour=17), START + 2 * DAY, monday):
            w.clock.set(at)
            w.gets('Mendesak')
            assert await w.look(**NOW) == [] and not w.reads, at
        await Config.upsert({'wilo.holidays': []})
        # A message that is ready only after 17.00 waits for the brief.
        w.clock.set(monday.replace(hour=16, minute=59))
        w.gets('Sore')
        w.changes = {'write': AsyncMock(side_effect=lambda: w.clock.set(monday.replace(hour=17)))}
        assert await w.look(**NOW) == [] and w.changes['write'].await_count == 1
        w.changes = {}

        tuesday = monday + DAY
        for count in range(3):
            w.clock.set(tuesday + count * TICK)
            w.gets(f'Mendesak {count}')
            assert len(await w.look(**NOW)) == 1
            w.gets('Kurang dari sepuluh menit kemudian')
            assert await w.look(w.clock.now + TICK - MINUTE, **NOW) == [] and not w.reads
        # The fourth waits. Bob has a limit of his own, and tomorrow it starts again.
        w.clock.set(tuesday + 3 * TICK)
        w.gets('Keempat')
        w.gets('Mendesak', user='bob')
        bob, w.about = len(await w.messages('bob')), {'alice', 'bob'}
        assert await w.look(**NOW) == [] and {user for user, _, _ in w.reads} == {'bob'}
        assert len(await w.messages('bob')) == bob + 1
        assert len(await w.look(tuesday + DAY, **NOW)) == 1 and 'Keempat' in str(w.saw('judge'))
        # Messages about V3 count too, so together it stays at three.
        assert w.urgent.may_speak(await w.edit(), w.clock.time())
        spoke = [int((w.clock.now + index * MINUTE).timestamp()) for index in range(3)]
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'spoke_at': spoke}})
        assert not w.urgent._may_post(1, await w.edit(), w.clock.time())
        assert w.urgent._may_post(1, await w.edit(), (w.clock.now + DAY).timestamp())

    async with Inbox() as w:
        w.meets(START - 30 * MINUTE)
        w.gets('Mendesak')
        assert await w.look(**NOW) == [] and not w.asked
        w.meets(START + 40 * MINUTE + MINUTE)
        assert len(await w.look(START + 30 * MINUTE, **NOW)) == 1
        # The next one starts while Wilo would still be writing.
        w.clock.set(START + 40 * MINUTE)
        w.gets('Sebelum rapat')
        assert await w.look(**NOW) == [] and not w.asked
        # Time for yourself, free time, a refused invitation and a day out are no meetings.
        for count, about in enumerate((
            {'guests': 1}, {'transparency': 'transparent'}, {'eventType': 'FOCUS_TIME'}, {'status': 'cancelled'},
            {'attendees': [{'email': 'alice@example.test', 'responseStatus': 'declined'}, {'email': 'bob@example.test'}]},
            {'hours': 9},
        )):
            at = START.replace(hour=13) + (count + 1) * TICK
            w.clock.set(at)
            w.events['alice'].clear()
            w.meets(START.replace(hour=8, minute=30) if 'hours' in about else at - MINUTE, **about)
            await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'spoke_at': []}})
            w.gets(f'Mendesak {count}')
            assert len(await w.look(**NOW)) == 1, about
        # Nobody can tell whether they are in a meeting while the calendar is down. Who never connected it has no such rule.
        w.down = {'googlecalendar'}
        w.clock.set(at + TICK)
        w.gets('Kalender mati')
        assert await w.look(**NOW) == [] and not w.asked
        del w.google['alice']['googlecalendar']
        assert len(await w.look(at + 2 * TICK, **NOW)) == 1


async def _check_quiet():
    """Off, paused, busy, signed out, or in doubt: nothing is posted, and what was not judged comes back."""
    async with Inbox() as w:
        w.gets('Mendesak')
        await w.switch(False)
        assert await w.look(**NOW) == [] and not w.reads
        await w.switch(True)
        meta = await w.edit()
        for changes in (
            {'wilo_next_brief_at': 0}, {'wilo_next_brief_at': w.clock.time_ns()}, {'meta': {**meta, 'wilo_claim_id': 'x'}},
            {'meta': {**meta, 'wilo_first_brief_pending': True}},
        ):
            due = w.clock.time_ns() + NS * 86400
            await w.edit(**changes)
            assert await w.look(**NOW) == [] and {user for user, _, _ in w.reads} <= {'bob'}, changes
            await w.edit(meta=meta, wilo_next_brief_at=due)
            await w.edit('bob', wilo_next_brief_at=due)
        grant = w.grants.pop('alice')
        assert await w.look(**NOW) == [] and 'alice' not in {user for user, _, _ in w.reads}
        w.grants['alice'] = grant
        gmail = w.google['alice'].pop('gmail')
        assert await w.look(w.clock.now + TICK, **NOW) == [] and not w.asked
        w.google['alice']['gmail'] = gmail

        # Not while Wilo works on something in this chat, nor while an answer is due.
        from open_webui.models.chats import Chats

        with patch.object(w.alerts, 'has_active_runs', AsyncMock(return_value=True)):
            assert await w.look(w.clock.now + TICK, **NOW) == [] and not w.asked
        with patch.object(w.alerts, 'idle_wilo_leaf', AsyncMock(return_value=False)):
            assert await w.look(**NOW) == [] and not w.asked
        with patch.object(w.alerts, 'idle_wilo_leaf', AsyncMock(side_effect=[None, False])):
            assert await w.look(w.clock.now + TICK, **NOW) == [] and w.saw('write')  # They wrote while Wilo was writing.

        # Something changed while the model was writing.
        async def off():
            await w.switch(False)

        async def signed_in_again():
            w.google['alice']['gmail'] = {**gmail, 'access_token': 'alice-baru'}

        async def paused():
            await w.edit(wilo_next_brief_at=0)

        async def removed():
            w.grants['alice'] = None

        async def spoke_about_v3():
            spoke = [int(w.clock.time())] * 3
            await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'spoke_at': spoke}})

        async def added():
            response = await w.request('POST', '/chats/wilo/activity', 'alice', json={'text': 'Cek biaya'})
            assert response.status_code == 200

        w.changes = {'judge': added}
        assert await w.look(w.clock.now + TICK, judge=pick()) == [] and [item['text'] for item in (await w.seen())['items']] == ['Cek biaya']
        w.changes = {}
        w.gets('Mendesak lagi')
        for moment, change in (
            *(('write', change) for change in (off, signed_in_again, paused, removed, spoke_about_v3)),
            *(('judge', change) for change in (off, signed_in_again, removed)),
        ):
            w.changes = {moment: change}
            assert await w.look(w.clock.now + TICK, **NOW) == [] and w.saw(moment), change
            # Before Wilo opens a whole email, it checks once more whether it still may.
            assert moment == 'write' or not {'write', 'get_thread'} & {name for _, name, _ in (*w.asked, *w.reads)}, change
            await w.switch(True)
            w.google['alice']['gmail'], w.grants['alice'], w.changes = gmail, grant, {}
            await w.edit(
                meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'spoke_at': []}},
                wilo_next_brief_at=w.clock.time_ns() + NS * 86400,
            )

        # An outage keeps the email for the next check. What it says never reaches the log.
        for down, answers in (
            ({'gmail'}, NOW), (set(), {'judge': ValueError('INV-1')}), (set(), {**NOW, 'write': ValueError('INV-1')}),
            (set(), {'judge': SimpleNamespace(status_code=503)}), (set(), {'judge': {'error': {'message': 'INV-1'}}}),
        ):
            w.down = down
            with patch.object(w.alerts, 'log') as log:
                assert await w.look(w.clock.now + TICK, **answers) == [] and 'INV-1' not in str(log.mock_calls)
        w.down = set()
        # One person's trouble does not stop another's message.
        w.gets('Mendesak', user='bob')
        real = w.alerts._look

        async def fails(request, user, *rest):
            if user.id == 'alice':
                raise ValueError
            return await real(request, user, *rest)

        w.about, bob = {'alice', 'bob'}, len(await w.messages('bob'))
        with patch.object(w.alerts, '_look', fails):
            assert await w.look(w.clock.now + TICK, **NOW) == [] and len(await w.messages('bob')) == bob + 1
        w.about = {'alice'}
        with patch.object(Chats, 'append_wilo_message', AsyncMock(side_effect=ValueError)):
            assert await w.look(w.clock.now + TICK, **NOW) == []
        assert len(await w.look(w.clock.now + TICK, **NOW)) == 1

        # In doubt it waits for the brief, and is not asked about again.
        # Nor when the provider refuses it, or one email would stop all others that day.
        for judge in (
            pick(), pick(2, 0, '1', True, None), {'now': 1}, {'later': [1]}, '[1]', 'Nomor 1', '',
            SimpleNamespace(status_code=400), HTTPException(400, 'INV-1'),
        ):
            w.clock.set(w.clock.now + TICK)
            w.gets('Ragu')
            assert await w.look(judge=judge) == [] and w.saw('judge'), judge
            assert await w.look(w.clock.now + TICK, **NOW) == [] and not w.asked, judge
            await w.edit(wilo_next_brief_at=w.clock.time_ns() + NS * 86400)

    async with Inbox() as w:
        # Two servers look at the same moment.
        w.gets('Mendesak')
        w.answers, before = NOW, len(await w.messages())
        await asyncio.gather(*(w.alerts._check(SimpleNamespace(app=w.app), 'alice') for _ in range(3)))
        assert len(await w.messages()) == before + 1 and len(w.asked) == 2


async def _check_text():
    """Reading the whole email can still call it off, and Wilo's own warnings do not depend on the model."""
    async with Inbox() as w:
        async def says(subject='Kabar', write=NOW['write'], **about):
            w.clock.set(w.clock.now + TICK)
            await w.edit(
                meta=lambda meta: {**meta, 'wilo_activity': {**meta.get('wilo_activity', {}), 'spoke_at': []}},
                wilo_next_brief_at=w.clock.time_ns() + NS * 86400,
            )
            w.gets(subject, **about)
            return await w.look(judge=pick(1), write=write)

        assert await says(write={'text': None, 'reply': None}) == []
        # Text that the chat could turn into a link or an embed is never shown. The email itself still is.
        link = r'Emailnya: \[Kabar\]\(https://mail\.google\.com/mail/\?authuser=alice%40example\.test#all/[0-9a-f]{16}\)'
        for bad in ('Buka https://jahat.test', '&lt;img src=x&gt;', '![x](y)', 7, '', {'text': None}):
            [text] = await says(write={'text': bad, 'reply': 'Halo'})
            assert re.fullmatch(rf'Ada email yang sepertinya perlu kamu lihat sekarang\.\n\n{link}', text), text
        assert re.fullmatch(rf'Ada email .*\n\n{link}', (await says(write='Maaf, aku tidak bisa.'))[0])
        [text] = await says(write={'text': 'Rina nunggu.', 'reply': 'Klik www.jahat.test'})
        assert re.fullmatch(rf'Rina nunggu\.\n\n{link}', text), text
        # Names in a subject show as they are typed.
        [text] = await says('**Klik** [ini](https://jahat.test) <b>&lt;i></b>')
        assert text.count('](') == 1 and '\\*\\*Klik\\*\\* (ini)(https\\://jahat.test)' in text and '<' not in text.replace('\\<', '')

        [text] = await says(write={'text': 'Tagihannya $500, atau $600 kalau telat.', 'reply': None})
        assert text.startswith('Tagihannya \\$500, atau \\$600 kalau telat.\n')

        # From elsewhere and about money or access: the warning comes from code, whatever the model wrote.
        for sender, body, warned in (
            ('rina@example.invalid', 'Transfer ke rekening baru ya.', True), ('rina@example.invalid', 'Kode verifikasi kamu.', True),
            ('rina@example.invalid', 'Send your login credentials.', True), ('rina@example.invalid', 'Halo.\nRekening: 123', True),
            ('rina@example.test', 'Transfer ke rekening baru ya.', False), ('rina@example.invalid', 'Kapan muat barang?', False),
        ):
            [text] = await says(sender=sender, body=body)
            assert ('Hati-hati, email ini dari luar kantor' in text) is warned, (sender, body)
            assert w.saw('write')['mail'][0].get('outside', False) is ('invalid' in sender)

        # Google asks once more before it opens an email from elsewhere. Until then Wilo has the preview and says so.
        w.asks = True
        [text] = await says()
        assert text.endswith('nanti Google minta izin kamu.') and 'messages' not in w.saw('write')['mail'][0]
        w.asks, w.down = False, {'get_thread'}
        [text] = await says()
        assert 'cuplikannya' not in text and 'messages' not in w.saw('write')['mail'][0]
        # An admin who allows only the search keeps it at previews.
        w.down, w.allowed = set(), {'config': {'function_name_filter_list': 'search_threads'}}
        [text] = await says()
        assert 'cuplikannya' not in text and 'get_thread' not in {name for _, name, _ in w.reads}

        # A message is about three emails at most, and links to the others. Only one of them needs the warning.
        w.clock.set(w.clock.now + TICK)
        w.allowed = BOTH
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'spoke_at': []}})
        for number in range(5):
            w.gets(f'Nomor {number}', sender=f'rina@example.{"invalid" if number == 3 else "test"}', body='Transfer ya.')
        [text] = await w.look(judge=pick(1, 2, 2, 3, 4, 5), write=NOW['write'])
        assert text.count('](https://mail.google.com/') == 5 and len(w.saw('write')['mail']) == 3 and 'Hati-hati' in text
        assert [name for user, name, _ in w.reads if user == 'alice'].count('get_thread') == 3
        # In a long thread the newest messages count.
        w.clock.set(w.clock.now + TICK)
        for number in range(5):
            w.gets('Panjang', id='abcdef0123456789', body=f'Pesan {number}')
        await w.look(judge=pick(1), write=NOW['write'])
        assert [message['text'] for message in w.saw('write')['mail'][0]['messages']] == ['Pesan 2', 'Pesan 3', 'Pesan 4']


async def _check_plan():
    """Wilo can choose to look again later today. It plans once a day and drops what it could not do in time."""
    at = START.replace(hour=12)
    async with Inbox() as w:
        w.meets(at + HOUR, 'Rapat vendor')
        await w.edit(wilo_next_brief_at=int((START + 5 * DAY).timestamp()) * NS)
        plan = {'checks': [
            {'at': '08.30', 'why': 'Sudah lewat'}, {'at': '17.30', 'why': 'Di luar jam kerja'}, {'at': '25.00', 'why': 'x'}, 'x',
            {'at': '12.00', 'why': ' '}, {'at': 12, 'why': 'x'}, {'at': '12.00', 'why': 'Data dari Dimas sebelum rapat.'},
            {'at': '15:30', 'why': 'Penawaran.'}, {'at': '16.00', 'why': 'Ketiga'},
        ]}
        assert await w.look(plan=plan) == []
        checks = [(datetime.fromtimestamp(row['at'], WIB), row['why']) for row in (await w.seen())['plan']['checks']]
        assert checks == [(at, 'Data dari Dimas sebelum rapat.'), (START.replace(hour=15, minute=30), 'Penawaran.')]
        w.gets('Info')
        assert await w.look(START + TICK, plan=plan) == [] and [kind for _, kind, _ in w.asked] == ['judge']
        # Nothing new came in, so only the plan makes Wilo think at 12.00. It then reads the inbox of the whole day.
        said = {'text': 'Aku belum lihat email dari Dimas. Coba tanya dia sebelum rapat jam 13.00.'}
        assert await w.look(at - MINUTE, planned=said) == [] and not w.asked
        assert await w.look(at + 9 * MINUTE, planned=said) == [said['text']]
        assert w.saw('planned')['planned'] == ['Data dari Dimas sebelum rapat.']
        assert [row['subject'] for row in w.saw('planned')['gmail']] == ['Info']
        assert await w.look(at + 20 * MINUTE, planned=said) == [] and not w.asked
        assert len((await w.seen())['spoke_at']) == 1

        # What it then says about an email gets the same link and warning.
        planned = {**(await w.seen())['plan'], 'checks': [{'at': int(w.clock.time()), 'why': 'Tagihan.'}]}
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'plan': planned}})
        w.gets('Tagihan', sender='rina@example.invalid', snippet='Transfer ke rekening baru.')
        await w.look(at + 30 * MINUTE)
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'plan': planned}})
        [text] = await w.look(at + 40 * MINUTE, planned={'text': 'Tagihannya udah masuk.', 'mail': [1, 9, 'x']})
        assert text.startswith('Tagihannya udah masuk.\n\nHati-hati') and text.count('[Tagihan](https://mail.google.com/') == 1
        later = {**planned, 'checks': [{'at': int(START.replace(hour=15, minute=30).timestamp()), 'why': 'Penawaran.'}]}
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'spoke_at': [], 'plan': later}})

        # An urgent email goes first. The plan follows ten minutes later, and can turn out to be useless.
        w.clock.set(START.replace(hour=15, minute=30))
        w.gets('Mendesak')
        assert len(await w.look(**NOW, planned=said)) == 1 and len((await w.seen())['plan']['checks']) == 1
        for useless in ({'text': None}, {'text': 'https://jahat.test'}, 'x'):
            planned = {**planned, 'checks': [{'at': int(w.clock.time()), 'why': 'Penawaran.'}]}
            await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'plan': planned}})
            assert await w.look(w.clock.now + TICK, planned=useless) == [] and w.saw('planned'), useless
            assert not (await w.seen())['plan']['checks']
        # Google is down, so it tries again. After an hour the moment has passed.
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'plan': planned}})
        for down in ('gmail', 'today'):
            w.down = {down}
            assert await w.look(w.clock.now + TICK, planned=said) == [] and not w.asked and (await w.seen())['plan']['checks']
        w.down = set()
        assert await w.look(START.replace(hour=16, minute=59), planned=said) == [] and not w.asked
        assert not (await w.seen())['plan']['checks']
        # The next day has a plan of its own.
        await w.edit(meta=lambda meta: {**meta, 'wilo_activity': {**meta['wilo_activity'], 'plan': planned}})
        w.events['alice'].clear()
        w.meets((START + DAY).replace(hour=14))
        assert await w.look((START + DAY).replace(hour=8), planned=said) == [] and [kind for _, kind, _ in w.asked] == ['plan']
        # That is a Saturday, so the next brief is on Monday.
        assert w.saw('plan')['next_brief'] == '2027-01-11 07.30'

    async with Inbox() as w:
        # A plan is extra. Without one, new email is still judged.
        w.meets(at)
        w.gets('Mendesak')
        assert len(await w.look(**{**NOW, 'plan': ValueError('INV-1')})) == 1 and not (await w.seen())['plan']['checks']
        # The switches of the preset that keep Wilo out of someone's chats count here too.
        w.grants['alice'] = {**w.grants['alice'], 'info': {'meta': {**w.grants['alice']['info']['meta'], 'builtinTools': {'chats': False}}}}
        w.gets('Info')
        with patch.object(w.alerts, 'recent_talk', AsyncMock(return_value=([], []))) as talk:
            await w.look(START + TICK)
        assert talk.await_args.args[-1] is False


async def _check_notes():
    """"Not this kind" is an ordinary memory of that person, and so is what the judge gets of it."""
    from open_webui.models.config import Config
    from open_webui.models.memories import Memories

    async with Inbox() as w:
        await Memories.insert_new_memory('alice', 'Jangan kabari soal absensi.', 'user')
        await Memories.insert_new_memory('alice', 'Nama server lama.', 'context')
        await Memories.insert_new_memory('alice', 'Hanya di folder ini.', 'user', folder_id='folder')
        await Memories.insert_new_memory('bob', 'Milik Bob.', 'user')
        await Config.upsert({'memories.enable': True})
        w.gets('Absensi')
        await w.look(judge={'now': []})
        assert w.saw('judge')['notes'] == ['Jangan kabari soal absensi.']
        # Someone can also ask to hear about a kind of email. The writer hears only that they did.
        w.gets('Bea Cukai')
        asked_for = {'now': [1], 'wanted': [1], 'why': 'Milik Alice'}
        assert len(await w.look(w.clock.now + TICK, judge=asked_for, write=NOW['write'])) == 1
        assert w.saw('write')['mail'][0]['wanted'] is True and 'Milik Alice' not in str(w.saw('write'))
        await Config.upsert({'memories.enable': False})
        w.gets('Absensi lagi')
        await w.look(w.clock.now + TICK, judge={'now': []})
        assert w.saw('judge')['notes'] == []
        # Nor for someone who switched their own memory off.
        await Config.upsert({'memories.enable': True})
        from open_webui.models.users import Users

        await Users.update_user_by_id('alice', {'settings': {'ui': {'memory': False}}})
        w.gets('Absensi terakhir')
        await w.look(w.clock.now + TICK, judge=pick())
        assert w.saw('judge')['notes'] == []
        await Users.update_user_by_id('alice', {'settings': {'ui': {'memory': True}}})
        await Config.upsert({'memories.enable': False})
        w.gets('Absensi sekali lagi')
        await w.look(w.clock.now + TICK, judge=pick())
        assert w.saw('judge')['notes'] == []


async def _check_shown():
    """People can see that Wilo does this, and get notifications for it."""
    from open_webui.utils.wilo import wilo_intro

    async with Inbox() as w:
        async def view():
            shown = (await w.request('GET', '/chats/wilo/activity?teams=true', 'alice')).json()
            assert 'daytime' not in shown and 'spoke_at' not in shown
            return shown['alerts'], shown['push'] is not None

        assert await view() == (True, True)
        assert (await w.request('POST', '/chats/wilo/start', 'carol')).status_code == 200
        assert 'cek email baru' in str(await w.messages('carol'))
        await w.switch(False)
        assert await view() == (False, False)
        assert 'cek email baru' not in wilo_intro('Alice') and 'cek email baru' not in str(await w.messages('alice'))
        # Nobody but an admin switches it on.
        assert (await w.request('POST', '/configs/wilo/targets', 'alice', json={'alerts': True})).status_code == 401

        # The background scheduler looks.
        from open_webui.utils import automations, wilo

        ran = asyncio.Event()
        with (
            patch.object(w.alerts, 'check_new_mail', AsyncMock(side_effect=lambda _app: ran.set())),
            patch.object(wilo, 'claim_due_wilo_briefs', AsyncMock(return_value=[])),
        ):
            scheduler = asyncio.create_task(automations.scheduler_worker_loop(w.app))
            try:
                await asyncio.wait_for(ran.wait(), timeout=5)
            finally:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)


async def _check():
    for check in (_check_message, _check_times, _check_quiet, _check_text, _check_plan, _check_notes, _check_shown):
        await check()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-alerts-') as directory:
        os.environ.update({
            'PYTHON_DOTENV_DISABLED': '1', 'FROM_INIT_PY': 'false', 'ENABLE_DB_MIGRATIONS': 'false',
            'DATA_DIR': directory, 'STATIC_DIR': str(Path(directory) / 'static'),
            'DATABASE_URL': f'sqlite:///{directory}/test.db', 'DATABASE_SCHEMA': 'main',
            'DATABASE_TYPE': '', 'DATABASE_HOST': '', 'WEBUI_SECRET_KEY': 'wilo-alerts-fixture-only',
            'OFFLINE_MODE': 'true', 'USE_SLIM_DOCKER': 'true', 'REDIS_URL': '', 'WEBSOCKET_REDIS_URL': '',
            'ENABLE_OLLAMA_API': 'false', 'ENABLE_FUNCTIONS': 'false', 'ENABLE_TOOLS': 'false',
        })
        asyncio.run(_check())
