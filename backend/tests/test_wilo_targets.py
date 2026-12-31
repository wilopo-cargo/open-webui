"""Team targets in Wilo: deadlines, scores, who may set and see them, and the locked company teams."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wilo_work import DAY, HOUR, MODEL, NEXT, SIGNED_IN, START, WIB, World, migrated  # noqa: E402

MONDAY = datetime(2027, 1, 11, 9, 0, tzinfo=WIB)
SAVE = {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': 0, 'label': 'Simpan'}}}
# Team: its parent, owners and members. Open WebUI also adds everyone to the teams above theirs.
TEAMS = {
    'co': (None, 'Contoh Group', ['eka'], ['dina', 'fitri', 'gita', 'alice', 'bob', 'carol']),
    'ops': ('co', 'Operations', ['fitri'], ['dina', 'alice', 'bob']),
    'imp': ('ops', 'Import Ops', ['dina'], ['alice', 'bob']),
    'fin': ('co', 'Finance', ['gita'], ['carol']),
    'club': (None, 'Klub Lari', ['dina'], ['alice']),
}


def test_wilo_targets():
    subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True)


def counts(score):
    return score['on_time'], score['late'], score['unknown']


class Office(World):
    """The company of TEAMS, with targets switched on. Admin is in no team."""

    async def __aenter__(self):
        await super().__aenter__()
        from open_webui.models.teams import Team, TeamMember
        from open_webui.models.users import User
        from open_webui.utils import wilo_targets

        self.targets = wilo_targets
        self.patches.enter_context(patch.object(wilo_targets, 'datetime', self.clock.datetime()))
        self.patches.enter_context(patch.object(wilo_targets, 'time', self.clock.time))
        async with self.db() as db:
            for uid in ('dina', 'eka', 'fitri', 'gita'):
                db.add(User(id=uid, name=uid.title(), email=f'{uid}@example.test', role='user',
                            last_active_at=1, created_at=1, updated_at=1))
            for id, (parent, name, owners, members) in TEAMS.items():
                db.add(Team(id=id, parent_id=parent, user_id='admin', name=name, is_private=True, created_at=1, updated_at=1))
                await db.flush()
                for role, users in (('owner', owners), ('member', members)):
                    for uid in users:
                        db.add(TeamMember(id=f'{id}-{uid}', team_id=id, user_id=uid, role=role, created_at=1, updated_at=1))
            await db.commit()
        for uid in ('dina', 'eka', 'fitri', 'gita'):
            self.grants[uid] = MODEL
        for uid in ('dina', 'eka', 'fitri', 'gita', 'carol'):
            assert (await self.request('POST', '/chats/wilo', uid)).status_code == 200
            assert (await self.request('POST', '/chats/wilo/start', uid)).status_code == 200
        from open_webui.models.config import Config

        await Config.upsert({'teams.enable': True, 'wilo.team': 'co'})
        return self

    async def tool(self, user, method='set', *, answer=SAVE, ask=True, **values):
        """Call the tool as Wilo's chat does. Returns its answer and the card the leader saw."""
        cards = []

        async def tap(event):
            assert event['type'] == 'request:user_input'
            cards.extend(event['data']['questions'])
            return await answer() if callable(answer) else answer

        with patch('open_webui.utils.models.get_available_wilo_model', AsyncMock(return_value=self.grants[user])):
            result = await self.targets.manage_target(
                method, **values, __user__={'id': user}, __event_call__=tap if ask else None
            )
        return json.loads(result), cards[0] if cards else None

    async def offered(self, name, user, chat_id, *, state=None, memory=False):
        """The tool as the model gets it in this chat, or None. state marks a background run."""
        from open_webui.utils.tools import get_builtin_tools

        request = SimpleNamespace(state=SimpleNamespace(**state or {}), app=self.app)
        tools = await get_builtin_tools(
            request, {'__user__': {'id': user, 'name': user, 'email': f'{user}@example.test', 'role': 'user',
                                   'last_active_at': 1, 'created_at': 1, 'updated_at': 1},
                      '__metadata__': {'chat_id': chat_id}}, {'memory': memory}, MODEL,
        )
        return tools.get(name)

    async def versions(self):
        from open_webui.models.wilo import WiloTarget
        from sqlalchemy import select

        async with self.db() as db:
            rows = await db.scalars(select(WiloTarget).order_by(WiloTarget.confirmed_at))
            return [(row.team_id, row.goal, row.due_days, row.starts_on) for row in rows]

    async def teams(self, user):
        response = await self.request('GET', '/chats/wilo/activity?teams=true', user)
        assert response.status_code == 200, response.text
        return {team['name']: team for team in response.json()['teams']}

    async def edit_team(self, id, **values):
        from open_webui.models.teams import Team

        async with self.db() as db:
            for name, value in values.items():
                setattr(await db.get(Team, id), name, value)
            await db.commit()

    async def set_role(self, team_id, user, role):
        from open_webui.models.teams import TeamMember
        from sqlalchemy import update

        async with self.db() as db:
            await db.execute(
                update(TeamMember).where(TeamMember.team_id == team_id, TeamMember.user_id == user).values(role=role)
            )
            await db.commit()

    async def company(self):
        async with self.db() as db:
            return await self.targets.load_company(db)

    async def inbox(self, user):
        from open_webui.models.notifications import Notification
        from sqlalchemy import select

        async with self.db() as db:
            rows = await db.scalars(
                select(Notification).where(Notification.user_id == user).order_by(Notification.created_at)
            )
            return [row.data['message'] for row in rows]


def _migration_check():
    from open_webui.models.wilo import WiloTarget

    with migrated(WiloTarget):
        pass


def _check_deadlines():
    """The clock, days off, the last second, and what nobody checked."""
    from open_webui.models.teams import Team
    from open_webui.models.wilo import WiloItem, WiloTarget
    from open_webui.utils.wilo_targets import Company, period_range

    def at(day, hour=9, minute=0, second=0):
        return datetime(2027, 1, day, hour, minute, second, tzinfo=WIB)

    def case(started, due_days, *, done=None, checked=None, now=at(31), holidays=()):
        company = Company(
            {'co': Team(id='co', name='Contoh')}, {'alice': {'co': 'member'}},
            [WiloTarget(team_id='co', due_days=due_days, goal=90, period='week', starts_on='2027-01-01')], frozenset(holidays),
        )
        item = WiloItem(
            source_key='v3_task:1', started_at=int(started.timestamp()), status='done' if done else 'open',
            done_at=int(done.timestamp()) if done else None, last_seen_at=int((checked or started).timestamp()),
        )
        [found] = company.cases('alice', [item], now)
        return found.due.day, found.state

    # 4 January 2027 is a Monday. After 17.00 and on days off, the clock starts on the next working day.
    for started, due_days, day in (
        (at(4), 0, 4), (at(4), 1, 5), (at(4, 16, 59), 0, 4), (at(4, 17), 0, 5), (at(4, 17), 2, 7),
        (at(8), 1, 9), (at(8), 2, 11), (at(9, 18), 0, 11), (at(10), 0, 11), (at(10), 1, 12),
    ):
        assert case(started, due_days)[0] == day, (started, due_days)
    assert case(at(8), 1, holidays=['2027-01-09'])[0] == 11
    assert case(at(8), 1, holidays=['2027-01-08', '2027-01-09', '2027-01-11'])[0] == 13

    assert case(at(4), 1, done=at(5, 23, 59, 59))[1] == 'on_time'
    assert case(at(4), 1, done=at(6, 0, 0, 0))[1] == 'late'
    # Late only when a check after the deadline still found it open. Until then nobody knows.
    assert case(at(4), 1, now=at(5, 23, 59, 59), checked=at(5, 17))[1] == 'waiting'
    assert case(at(4), 1, now=at(6, 7), checked=at(5, 17, 59))[1] == 'unknown'
    assert case(at(4), 1, now=at(6, 7), checked=at(6, 7))[1] == 'late'

    assert period_range(date(2027, 1, 10), 'week') == (date(2027, 1, 4), date(2027, 1, 10))
    assert period_range(date(2027, 1, 31), 'month') == (date(2027, 1, 1), date(2027, 1, 31))
    assert period_range(date(2027, 2, 1), 'month') == (date(2027, 2, 1), date(2027, 2, 28))

    def company(*versions):
        return Company({'co': Team(id='co', name='Contoh')}, {'alice': {'co': 'member'}}, [
            WiloTarget(team_id='co', due_days=due_days, goal=goal, period=period, starts_on=starts_on)
            for due_days, goal, period, starts_on in versions
        ], frozenset())

    def closed(month, day, done=None):
        started = datetime(2027, month, day, 9, tzinfo=WIB)
        return WiloItem(source_key='v3_task:1', status='done', started_at=int(started.timestamp()),
                        done_at=int((started + (done or HOUR)).timestamp()), last_seen_at=0)

    # The version on the day the clock starts decides. After 17.00 on Saturday that is Monday.
    changed = company((5, 90, 'week', '2027-01-01'), (0, 90, 'week', '2027-01-11'))
    for hour, day in ((9, 15), (18, 11)):
        [found] = changed.cases('alice', [WiloItem(
            source_key='v3_task:1', status='open', started_at=int(at(9, hour).timestamp()), last_seen_at=0,
        )], at(9, 19))
        assert found.due.day == day

    # March counts per month. From 1 April, a Thursday, it counts per week, and no day counts twice.
    switched = company((0, 80, 'month', '2027-03-01'), (0, 90, 'week', '2027-04-01'))
    items = [closed(3, 5), closed(3, 12), closed(3, 30, 2 * DAY), closed(4, 1)]
    cases = switched.cases('alice', items, datetime(2027, 4, 2, 9, tzinfo=WIB))
    march, april = (switched.score('co', cases, date(2027, *day)) for day in ((3, 31), (4, 2)))
    assert (march['period'], counts(march['now']), march['before']) == ('month', (2, 1, 0), None)
    assert (march['next']['period'], march['next']['starts_on']) == ('week', '2027-04-01')
    assert (april['period'], counts(april['now']), april['next']) == ('week', (1, 0, 0), None)
    assert (april['before']['period'], april['before']['goal'], counts(april['before'])) == ('month', 80, (2, 1, 0))


async def _check_people():
    """Which team someone's requests count for, and who leads whom."""
    async with Office() as w:
        company = await w.company()
        assert {uid: company.home(uid) for uid in company.roles} == {
            'alice': 'imp', 'bob': 'imp', 'dina': 'imp', 'fitri': 'ops', 'carol': 'fin', 'gita': 'fin', 'eka': 'co',
        }
        assert [company.teams[id].name for id in company.order()] == ['Contoh Group', 'Finance', 'Operations', 'Import Ops']
        leads = {uid: [id for id in company.order() if company.leads(uid, id)] for uid in ('eka', 'fitri', 'dina', 'alice', 'admin')}
        assert leads == {
            'eka': ['co', 'fin', 'ops', 'imp'], 'fitri': ['ops', 'imp'], 'dina': ['imp'], 'alice': [], 'admin': [],
        }
        # Someone who leads a team and also the one above it counts for the lower one.
        company.roles['fitri']['co'] = 'owner'
        assert company.home('fitri') == 'ops'
        company.roles['fitri']['co'] = 'member'
        # Leading two teams side by side counts for the team above. Being in two counts nowhere, and the admin sees who.
        company.roles['fitri']['fin'] = 'owner'
        assert company.home('fitri') == 'co'
        from open_webui.models.teams import TeamMember

        async with w.db() as db:
            db.add(TeamMember(id='x', team_id='fin', user_id='alice', role='member', created_at=1, updated_at=1))
            # Someone who is only invited to lead a team does not lead it.
            db.add(TeamMember(id='y', team_id='fin', user_id='bob', role='owner', status='invited', created_at=1, updated_at=1))
            await db.commit()
        settings = (await w.request('GET', '/configs/wilo/targets', 'admin')).json()
        settings.pop('people')
        assert settings == {
            'team_id': 'co', 'holidays': [], 'blockers': False, 'tips': False, 'questions': False, 'rules': False, 'alerts': False,
            'threads': 'off', 'thread_testers': [], 'uncounted': ['alice'],
        }
        assert not (await w.company()).leads('bob', 'fin')
        # An archived team has no leader and no people. Without the company there are no targets.
        await w.edit_team('fin', archived_at=1)
        company = await w.company()
        assert 'fin' not in company.teams and not company.leads('gita', 'fin') and company.home('carol') == 'co'
        await w.edit_team('co', archived_at=1)
        assert await w.company() is None


async def _check_setting():
    """Only admins switch targets on, for a real top team. Without it nothing changes for anyone."""
    async with Office() as w:
        for user in ('dina', None):
            assert (await w.request('GET', '/configs/wilo/targets', user)).status_code == 401
            assert (await w.request('POST', '/configs/wilo/targets', user, json={'team_id': ''})).status_code == 401

        async def save(**form):
            return await w.request('POST', '/configs/wilo/targets', 'admin', json=form)

        await w.edit_team('club', archived_at=1)
        for wrong in ('nope', 'imp', 'club'):
            assert (await save(team_id=wrong)).status_code == 400
        assert (await save(team_id='co', holidays=['1 Januari'])).status_code == 422
        saved = await save(team_id='co', holidays=['2027-03-11', '2027-01-01', '2027-03-11'])
        assert saved.json()['holidays'] == ['2027-01-01', '2027-03-11']
        await w.tool('dina', due_days=1, goal=90)
        assert (await w.teams('dina'))['Import Ops']['target']['goal'] == 90
        assert (await save(team_id='')).status_code == 200
        assert await w.teams('dina') == {} and (await w.tool('dina', due_days=1, goal=50))[0].get('error')
        await save(team_id='co')
        await w.mode('shadow')
        assert await w.teams('dina') == {} and (await w.tool('dina', due_days=1, goal=50))[0].get('error')


async def _check_saving():
    """The AI only proposes. A leader's tap saves, and only for a team they still lead."""
    from open_webui.models.teams import Teams

    async with Office() as w:
        # Not a leader, being an admin, or missing values: no card and nothing saved.
        for user in ('alice', 'admin'):
            w.grants.setdefault(user, MODEL)
            result, card = await w.tool(user, team='Import Ops', due_days=1, goal=90)
            assert 'does not lead' in result['error'] and card is None
        for values in ({}, {'goal': 90}, {'due_days': 1}, {'due_days': 31, 'goal': 90}, {'due_days': 1, 'goal': 101},
                       {'due_days': -1, 'goal': 90}, {'due_days': 1, 'goal': 0}, {'due_days': 1, 'goal': 90, 'period': 'day'},
                       {'due_days': 1.5, 'goal': 90}, {'due_days': 1, 'goal': 97.5}):
            result, card = await w.tool('dina', **values)
            assert 'error' in result and card is None, values
        # Someone else's team, and an outside club, are not on offer.
        for team in ('Finance', 'Klub Lari'):
            result, card = await w.tool('dina', team=team, due_days=1, goal=90)
            assert result['error'] == 'Ask which team. They lead: Import Ops.' and card is None

        # Anything but Simpan changes nothing. Neither does a chat without a browser.
        no = {'status': 'answered', 'answers': {'confirm': {'type': 'option', 'option_index': 1, 'label': 'Jangan'}}}
        typed = {'status': 'answered', 'answers': {'confirm': {'type': 'other', 'text': 'Simpan'}}}
        for answer in (no, typed, {'status': 'cancelled', 'answers': {}}, {'error': 'Client session disconnected.'}, None, True):
            result, card = await w.tool('dina', due_days=1, goal=90, answer=answer)
            assert result['saved'] is False and card, answer
        assert 'browser' in (await w.tool('dina', due_days=1, goal=90, ask=False))[0]['error']
        assert await w.versions() == [] and not await w.inbox('alice')

        # Losing the team, or a new day, while the card is open.
        async def demoted():
            await Teams.set_member_role('imp', ['dina'], 'member')
            return SAVE

        async def next_day():
            w.clock.set(START + DAY)
            return SAVE

        assert (await w.tool('dina', due_days=1, goal=90, answer=demoted))[0]['saved'] is False
        await Teams.set_member_role('imp', ['dina'], 'owner')
        assert (await w.tool('dina', due_days=1, goal=90, answer=next_day))[0]['saved'] is False
        w.clock.set(START)
        # Without the message to the team there is no new target either.
        with patch('open_webui.models.notifications.insert_notifications', side_effect=RuntimeError):
            assert 'Nothing was changed' in (await w.tool('dina', due_days=1, goal=90))[0]['error']
        assert await w.versions() == []

        # The card states what will happen, from checked values. The team hears about it, the leader does not.
        result, card = await w.tool('dina', due_days=1, goal=90)
        assert result == {'saved': True, 'team': 'Import Ops', 'starts_on': '2027-01-08', 'people_notified': 2}
        assert card['header'] == 'Target tim Import Ops' and card['allow_other'] is False
        assert card['question'] == (
            'Permintaan di V3 selesai dalam 1 hari kerja, minimal 90% tepat waktu, dihitung per minggu. '
            'Berlaku untuk permintaan yang masuk mulai 8 Jan.'
        )
        assert [option['label'] for option in card['options']] == ['Simpan', 'Jangan'] and card['recommended'] is False
        assert card['options'][0]['description'] == 'Berlaku untuk 2 orang lain. Wilo memberi tahu mereka.'
        assert await w.versions() == [('imp', 90, 1, '2027-01-08')]
        for user, count in (('alice', 1), ('bob', 1), ('dina', 0), ('fitri', 0), ('carol', 0), ('eka', 0)):
            assert len(await w.inbox(user)) == count, user
        assert (await w.inbox('alice'))[0].startswith('Dina menetapkan target tim Import Ops: permintaan di V3 selesai')

    async with Office() as w:
        # Fitri leads the team above and is first, while Dina's card is open. Dina's tap must not replace that target.
        async def first():
            assert (await w.tool('fitri', team='import ops', due_days=2, goal=80))[0]['saved']
            return SAVE

        assert (await w.tool('dina', due_days=1, goal=90, answer=first))[0]['saved'] is False
        assert await w.versions() == [('imp', 80, 2, '2027-01-08')]


async def _check_changes():
    """A change waits for the next period, and the target closest to someone wins."""
    async with Office() as w:
        await w.tool('fitri', team='Operations', due_days=3, goal=80)
        company = await w.company()
        assert company.target('imp', date(2027, 1, 8)).goal == 80 and company.target('fin', date(2027, 1, 8)) is None
        # Operations already covers Import Ops, so its own first target waits for Monday.
        w.clock.set(START + HOUR)
        result, card = await w.tool('dina', due_days=1, goal=90)
        assert result['starts_on'] == '2027-01-11'
        assert 'Sekarang: selesai dalam 3 hari kerja, minimal 80% tepat waktu' in card['question']
        shown = (await w.teams('dina'))['Import Ops']['target']
        assert (shown['team'], shown['goal'], shown['next']['goal'], shown['next']['starts_on']) == (
            'Operations', 80, 90, '2027-01-11',
        )
        # The last word before Monday counts, and a later change keeps the running week as it was.
        w.clock.set(START + 2 * HOUR)
        await w.tool('dina', due_days=2, goal=95)
        w.clock.set(MONDAY)
        await w.tool('dina', due_days=0, goal=99, period='month')
        company = await w.company()
        found = [company.target('imp', date(2027, 1, day)) for day in (10, 11, 17, 18)]
        assert [(row.goal, row.due_days) for row in found] == [(80, 3), (95, 2), (95, 2), (99, 0)]
        # Import Ops follows its own target now, so a change above is no news there.
        heard = len(await w.inbox('alice'))
        result, card = await w.tool('fitri', team='Operations', due_days=3, goal=80)
        assert result['people_notified'] == 0 and len(await w.inbox('alice')) == heard
        assert card['options'][0]['description'] == 'Belum ada orang lain yang ikut target ini.'
        # A monthly target changes on the first of the next month, and stays monthly unless the leader says otherwise.
        w.clock.set(datetime(2027, 1, 20, 9, 0, tzinfo=WIB))
        result, card = await w.tool('dina', due_days=1, goal=98)
        assert result['starts_on'] == '2027-02-01' and 'minimal 98% tepat waktu, dihitung per bulan' in card['question']
        w.clock.set(datetime(2027, 1, 20, 10, 0, tzinfo=WIB))
        result, card = await w.tool('dina', 'stop')
        assert result['starts_on'] == '2027-02-01'
        assert card['question'] == (
            'Target tim Import Ops berhenti mulai 1 Feb. Setelah itu tim ini ikut target Operations: '
            'selesai dalam 3 hari kerja, minimal 80% tepat waktu, dihitung per minggu.'
        )
        assert (await w.company()).target('imp', date(2027, 2, 1)).goal == 80
        assert (await w.inbox('alice'))[-1].startswith(
            'Dina menghentikan target tim Import Ops mulai 1 Feb. Setelah itu tim ini ikut target Operations: selesai dalam 3'
        )
        assert 'no target of its own' in (await w.tool('gita', 'stop'))[0]['error']


async def _check_scores():
    """The employee and the leader see the same numbers, and every request behind them."""
    from open_webui.utils.mcp.client import MCPConnectionHTTPError

    async with Office() as w:
        w.erp.assign(1, '101', START - 2 * DAY, 'Sebelum target')
        await w.check()
        await w.tool('dina', due_days=1, goal=90)
        await w.tool('eka', team='Contoh Group', due_days=5, goal=70)
        for number, title in ((2, 'Tepat waktu'), (3, 'Terlambat ditutup'), (4, 'Belum ditutup'), (5, 'Pindah ke Bob')):
            w.erp.assign(number, '101', START + timedelta(minutes=number), title)
        w.erp.assign(6, '102', START + HOUR, 'Milik Bob')
        await w.check(START + NEXT)
        view = await w.activity()
        # Requests from before the target stay in the list without a deadline.
        assert [(row['title'], row['due'], row['late']) for row in view['open']] == [
            ('Tepat waktu', '2027-01-09', False), ('Terlambat ditutup', '2027-01-09', False),
            ('Belum ditutup', '2027-01-09', False), ('Pindah ke Bob', '2027-01-09', False), ('Sebelum target', None, False),
        ]
        assert counts(view['target']['now']) == (0, 0, 0) and view['cases'] == []

        saturday = datetime(2027, 1, 9, 16, 0, tzinfo=WIB)
        w.erp.close(2, saturday)
        w.erp.tasks['5'].update(owner='102', assigned_at=saturday, updated_at=saturday)
        await w.check(saturday + HOUR)
        w.erp.close(3, MONDAY - 2 * HOUR)
        w.erp.close(6, MONDAY - 2 * HOUR)
        await w.check(MONDAY)

        # Due on Saturday, so they count for last week. The moved request counts for Bob, from when he got it.
        view = await w.activity()
        assert counts(view['target']['now']) == (0, 0, 0) and view['target']['next'] is None
        assert (counts(view['target']['before']), view['target']['before']['goal']) == ((1, 2, 0), 90)
        assert [(row['title'], row['late']) for row in view['open']] == [('Belum ditutup', True), ('Sebelum target', False)]
        team = (await w.teams('dina'))['Import Ops']
        assert counts(team['target']['before']) == (1, 3, 0)
        assert [(row['title'], row['person'], row['due']) for row in team['late']] == [('Belum ditutup', 'alice', '2027-01-09')]
        assert [(row['name'], row['open'], row['checked_at'] is None) for row in team['people']] == [
            ('alice', 2, False), ('bob', 1, False), ('Dina', 0, True),
        ]
        assert (await w.activity('bob'))['open'][0]['due'] == '2027-01-11'

        # In chat, a leader can ask for every request behind one person's score. Nobody else can.
        alice, _ = await w.tool('dina', 'view', person='Alice')
        assert (counts(alice['period_before']), alice['target']['goal'], alice['team']) == ((1, 2, 0), 90, 'Import Ops')
        assert [(row['title'], row['state'], row['done']) for row in alice['requests']] == [
            ('Sebelum target', 'open', None), ('Tepat waktu', 'on_time', '2027-01-09 16:00'),
            ('Terlambat ditutup', 'late', '2027-01-11 07:00'), ('Belum ditutup', 'late', None),
        ]
        for user in ('gita', 'alice'):
            assert 'Nobody with this name' in (await w.tool(user, 'view', person='alice'))[0]['error'], user
        assert set((await w.tool('eka', 'view', person='a'))[0]['found']) > {'alice', 'Dina'}

        # Each leader sees their own part of the company. Others, and an admin without a team, see nothing.
        everyone = await w.teams('eka')
        assert set(everyone) == {'Contoh Group', 'Finance', 'Operations', 'Import Ops'}
        assert set(await w.teams('fitri')) == {'Operations', 'Import Ops'}
        # Teams above add up the requests below them, each with its own deadline, against their own goal.
        for name, expected in (('Contoh Group', (1, 3, 0)), ('Operations', (1, 3, 0)), ('Finance', (0, 0, 0))):
            before = everyone[name]['target']['before']
            assert (counts(before), before['goal']) == (expected, 70), name
        assert await w.teams('alice') == {} and set(await w.teams('gita')) == {'Finance'}
        w.grants['admin'] = MODEL
        await w.request('POST', '/chats/wilo', 'admin')
        await w.request('POST', '/chats/wilo/start', 'admin')
        assert await w.teams('admin') == {}

        # Reopened in V3: the same deadline counts again.
        w.erp.reopen(2, w.clock.now)
        await w.check(MONDAY + NEXT)
        assert counts((await w.activity())['target']['before']) == (0, 3, 0)
        # V3 refusing Alice hides her own list. What was already late stays late for her leader.
        with patch.object(w.erp, 'refused', MCPConnectionHTTPError(403)):
            await w.check(w.clock.now + NEXT)
        assert (await w.activity())['open'] == []
        team = (await w.teams('dina'))['Import Ops']
        assert counts(team['target']['before']) == (0, 4, 0) and 'Belum ditutup' in [row['title'] for row in team['late']]
        await w.check(w.clock.now + NEXT)

        # This week's cases are listed with the score. A lost sign-in leaves them open, never late or on time.
        w.erp.assign(7, '101', w.clock.now, 'Minggu ini')
        await w.check(w.clock.now + NEXT)
        await w.sign_in(token={})
        wednesday = datetime(2027, 1, 13, 9, 0, tzinfo=WIB)
        await w.check(wednesday)
        assert (await w.activity())['open'] == []
        team = (await w.teams('dina'))['Import Ops']
        assert counts(team['target']['now']) == (0, 1, 1)
        assert [(row['name'], counts(row['score'])) for row in team['people']] == [
            ('alice', (0, 0, 1)), ('bob', (0, 1, 0)), ('Dina', (0, 0, 0)),
        ]
        await w.sign_in(token=SIGNED_IN)
        await w.check(wednesday + NEXT)
        view = await w.activity()
        assert counts(view['target']['now']) == (0, 1, 0)
        assert [(row['title'], row['state']) for row in view['cases']] == [('Minggu ini', 'late')]


async def _check_card_and_brief():
    """The card shows what the target would have scored. The brief names deadlines and new targets."""
    async with Office() as w:
        for number in range(1, 4):
            w.erp.assign(number, '101', START - 3 * DAY, f'Lama {number}')
        for number in range(1, 3):
            w.erp.close(number, START - 2 * DAY)
        await w.check()
        _, card = await w.tool('dina', due_days=1, goal=90, answer=None)
        assert card['question'].endswith('Dengan target ini, 2 dari 3 permintaan yang sudah tercatat tepat waktu (66%).')
        assert (await w.line()).startswith('Ada 1 permintaan yang belum selesai di V3 (yang masuk sebelum 1 Jan tidak dihitung):')

        await w.tool('dina', due_days=1, goal=90)
        w.erp.assign(5, '101', START + HOUR, 'Batas Sabtu')
        w.erp.assign(6, '101', datetime(2027, 1, 9, 9, 0, tzinfo=WIB), 'Batas Senin')
        await w.check(datetime(2027, 1, 9, 9, 31, tzinfo=WIB))
        w.erp.assign(7, '101', datetime(2027, 1, 9, 18, 0, tzinfo=WIB), 'Batas Selasa')
        await w.check(datetime(2027, 1, 11, 7, 0, tzinfo=WIB))
        w.clock.set(datetime(2027, 1, 11, 7, 30, tzinfo=WIB))
        lines = (await w.line()).split('\n')
        assert lines[0] == 'Ada 4 permintaan yang belum selesai di V3, 1 lewat batas (yang masuk sebelum 1 Jan tidak dihitung):'
        assert [line.rpartition(', ')[2] for line in lines[1:]] == [
            'lewat batas sejak 9 Jan', 'batas hari ini', 'batas besok', 'sudah 6 hari',
        ]
        # A target confirmed since the brief before is announced once, to the people it covers, also when a brief is late.
        told, carol = {}, {}
        await w.line(told)
        w.clock.set(datetime(2027, 1, 12, 9, 0, tzinfo=WIB))
        await w.tool('dina', due_days=2, goal=95)
        await w.check()
        w.clock.set(datetime(2027, 1, 12, 10, 0, tzinfo=WIB))
        assert (await w.line(told)).split('\n\n')[0].replace('\\', '') == (
            'Dina menetapkan target tim Import Ops: permintaan di V3 selesai dalam 2 hari kerja, minimal 95% tepat waktu, '
            'dihitung per minggu. Berlaku untuk permintaan yang masuk mulai 18 Jan.'
        )
        assert await w.line(carol, 'carol') is None
        await w.check(datetime(2027, 1, 13, 7, 0, tzinfo=WIB))
        w.clock.set(datetime(2027, 1, 13, 7, 30, tzinfo=WIB))
        assert (await w.line(told)).startswith('Ada 4 permintaan')

    async with Office() as w:
        # A first target that changes on the same day: the brief names the one that runs now and the one after it.
        await w.edit_team('imp', name='Impor [x](https://jahat.test) *QC*')
        await w.tool('dina', due_days=0, goal=90)
        w.clock.set(START + HOUR)
        await w.tool('dina', due_days=2, goal=95)
        w.clock.set(START + DAY)
        news = (await w.line()).split('\n\n')
        assert [re.search(r'mulai (\d+ \w+)', line)[1] for line in news] == ['8 Jan', '11 Jan']
        assert not any('](' in line or ' *' in line for line in news), news

    async with Office() as w:
        # A new target above is tried on old requests with its own deadline, not with the one the team had before.
        await w.tool('dina', due_days=0, goal=90)
        w.erp.assign(1, '101', START + HOUR)
        w.erp.close(1, MONDAY)
        w.clock.set(START + 2 * HOUR)
        await w.tool('dina', 'stop')
        await w.check(MONDAY + HOUR)
        _, card = await w.tool('fitri', team='Operations', due_days=5, goal=80, answer=None)
        assert card['question'].endswith('1 dari 1 permintaan yang sudah tercatat tepat waktu (100%).')


async def _check_excluding():
    """A leader above the owner takes a late request out of the score. Everyone behind the score sees why."""
    async with Office() as w:
        async def exclude(user, number, why, owner='alice'):
            item = (await w.items(owner))[str(number)]
            return await w.request('POST', f'/chats/wilo/cases/{item.id}', user, json={'why': why})

        async def state(number, owner='alice'):
            cases = (await w.activity(owner))['cases']
            return next((row for row in cases if row['url'].endswith(f'/task/{number}/detail')), None)

        w.erp.employees['dina'] = '104'
        from open_webui.models.oauth_sessions import OAuthSessions

        w.clock.set(START - HOUR)
        await OAuthSessions.create_session('dina', 'mcp:erp', SIGNED_IN)
        w.clock.set(START)
        await w.tool('dina', due_days=0, goal=90)
        for number, employee, title in (
            (1, '101', 'Masih terbuka'), (2, '101', 'Selesai telat'), (3, '101', 'Tepat waktu'), (4, '104', 'Milik Dina'),
        ):
            w.erp.assign(number, employee, START, title)
        w.erp.close(3, START + HOUR)
        await w.check()
        assert (await exclude('dina', 1, 'Belum lewat batas')).status_code == 409
        w.erp.close(2, START + DAY)
        # After the deadline but before a check nobody knows, so there is nothing to take out yet.
        w.clock.set(START + DAY)
        assert (await exclude('dina', 1, 'Belum pasti')).status_code == 409
        await w.check(START + DAY)
        assert counts((await w.activity())['target']['now']) == (1, 2, 0)

        for user in ('alice', 'bob', 'carol', 'gita', 'admin'):
            assert (await exclude(user, 1, 'Bukan urusanku')).status_code == 404, user
        assert (await exclude('dina', 3, 'Tepat waktu')).status_code == 409
        # Nobody takes out their own, and neither does someone who leads the same team. The leader above can.
        assert (await exclude('dina', 4, 'Punyaku sendiri', owner='dina')).status_code == 404
        await w.set_role('imp', 'bob', 'owner')
        assert (await exclude('bob', 4, 'Rekan sendiri', owner='dina')).status_code == 404
        await w.set_role('imp', 'bob', 'member')
        assert [row['may_exclude'] for row in (await w.teams('dina'))['Import Ops']['late']] == [True, False]
        assert (await exclude('fitri', 4, 'Libur setempat', owner='dina')).status_code == 200
        for why in ('  ', 'Transfer Rp 500.000 belum masuk'):
            assert (await exclude('dina', 1, why)).status_code == 400

        response = await exclude('dina', 1, 'Menunggu  Finance')
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        [team] = response.json()
        assert [row['title'] for row in team['late']] == [] and team['target']['now'] == {
            'on_time': 1, 'late': 1, 'unknown': 0, 'excluded': 2,
        }
        rows = {row['title']: row for row in team['settled']}
        assert set(rows) == {'Masih terbuka', 'Selesai telat', 'Milik Dina'}
        assert (rows['Masih terbuka']['excluded_by'], rows['Masih terbuka']['why']) == ('Dina', 'Menunggu Finance')
        assert (rows['Milik Dina']['excluded_by'], rows['Milik Dina']['may_exclude']) == ('Fitri', False)
        assert (rows['Selesai telat']['excluded_by'], rows['Selesai telat']['done']) == (None, True)
        # Its owner sees who and why. Without a deadline it is no longer called late, here or in the brief.
        shown = await state(1)
        assert (shown['state'], shown['excluded_by'], shown['why']) == ('excluded', 'Dina', 'Menunggu Finance')
        [opened] = (await w.activity())['open']
        assert (opened['due'], opened['late']) == (None, False) and 'lewat batas' not in await w.line()
        # The leaders above see it in their numbers too, and it stays out when V3 closes the request.
        assert (await w.teams('eka'))['Import Ops']['target']['now']['excluded'] == 2
        w.erp.close(1, START + DAY + HOUR)
        await w.check(START + DAY + 2 * HOUR)
        assert (await state(1))['state'] == 'excluded'

        # Any leader above can count it again, once.
        assert (await exclude('fitri', 1, None)).status_code == 200
        assert (await exclude('fitri', 1, None)).status_code == 409
        assert ((await state(1))['state'], (await state(1))['excluded_by']) == ('late', None)
        # Two leaders decide at the same moment. The first reason counts, and the other leader hears that it changed.
        responses = await asyncio.gather(exclude('dina', 1, 'Alasan Dina'), exclude('fitri', 1, 'Alasan Fitri'))
        assert sorted(response.status_code for response in responses) == [200, 409]
        winner = 'Dina' if responses[0].status_code == 200 else 'Fitri'
        assert ((await state(1))['excluded_by'], (await state(1))['why']) == (winner, f'Alasan {winner}')

        # Last week can still be corrected this week, and its owner reads that too. After that only open ones stay.
        await w.check(MONDAY)
        assert len((await w.teams('dina'))['Import Ops']['settled']) == 3
        assert (await exclude('dina', 2, 'Koreksi hari Senin')).status_code == 200
        assert (await state(2))['why'] == 'Koreksi hari Senin' and (await state(1))['state'] == 'excluded'
        await w.check(MONDAY + 7 * DAY)
        assert [row['title'] for row in (await w.teams('dina'))['Import Ops']['settled']] == ['Milik Dina']
        # V3 gives it to her again. That is a new deadline, so what a leader decided before no longer counts.
        w.erp.assign(1, '101', MONDAY + 7 * DAY, 'Masih terbuka')
        await w.check(MONDAY + 7 * DAY + NEXT)
        assert await state(1) is None and (await w.items('alice'))['1'].excluded_by is None


async def _check_lock():
    """Leaders see their people's requests, so only admins decide who is in the company's teams."""
    async with Office() as w:
        from open_webui.models.config import Config
        from open_webui.routers import teams

        w.app.include_router(teams.router, prefix='/teams')
        locked = [
            ('dina', 'POST', '/teams/id/imp/members/add', {'user_ids': ['carol']}),
            ('dina', 'POST', '/teams/id/imp/members/remove', {'user_ids': ['bob']}),
            ('dina', 'POST', '/teams/id/imp/members/role', {'user_ids': ['bob'], 'role': 'owner'}),
            ('alice', 'POST', '/teams/id/imp/members/remove', {'user_ids': ['alice']}),
            ('dina', 'POST', '/teams/id/imp/update', {'name': 'Import Ops', 'parent_id': 'club'}),
            ('dina', 'POST', '/teams/id/club/update', {'name': 'Klub Lari', 'parent_id': 'imp'}),
            ('dina', 'POST', '/teams/create', {'name': 'Tim baru', 'parent_id': 'imp'}),
            ('dina', 'POST', '/teams/id/imp/archive', None),
            ('dina', 'DELETE', '/teams/id/imp/delete', None),
            ('eka', 'POST', '/teams/id/co/members/add', {'user_ids': ['admin']}),
        ]
        await Config.upsert({'user.permissions': {'features': {'teams': True}}})
        # Members whom the leader lets manage the team are locked out too, and so is a leader of a team above the company.
        await w.edit_team('imp', permissions={'manage_members': 'member', 'manage_team': 'member'})
        async with w.db() as db:
            from open_webui.models.teams import Team, TeamMember

            db.add(Team(id='top', user_id='admin', name='Holding', is_private=True, created_at=1, updated_at=1))
            await db.flush()
            db.add(TeamMember(id='top-carol', team_id='top', user_id='carol', role='owner', created_at=1, updated_at=1))
            await db.commit()
        await w.edit_team('co', parent_id='top')
        locked += [
            ('alice', 'POST', '/teams/id/imp/members/add', {'user_ids': ['carol']}),
            ('carol', 'POST', '/teams/id/top/members/remove', {'user_ids': ['alice']}),
        ]
        for user, method, path, body in locked:
            response = await w.request(method, path, user, json=body)
            assert response.status_code == 403, (user, path, response.status_code, response.text)
        await w.edit_team('co', parent_id=None)
        await w.edit_team('fin', archived_at=1)
        assert (await w.request('POST', '/teams/id/fin/restore', 'gita')).status_code == 403
        await w.edit_team('fin', archived_at=None)
        # A public company team cannot be joined either.
        await w.edit_team('co', is_private=False)
        await w.edit_team('fin', is_private=False)
        assert (await w.request('POST', '/teams/id/fin/join', 'alice')).status_code == 403

        # A new name is fine, admins can do all of it, and teams outside the company work as before.
        assert (await w.request('POST', '/teams/id/imp/update', 'dina', json={'name': 'Impor'})).status_code == 200
        assert (await w.request('POST', '/teams/id/imp/members/add', 'admin', json={'user_ids': ['carol']})).status_code == 200
        assert (await w.request('POST', '/teams/id/club/members/add', 'dina', json={'user_ids': ['bob']})).status_code == 200
        await Config.upsert({'wilo.team': ''})
        assert (await w.request('POST', '/teams/id/imp/members/remove', 'dina', json={'user_ids': ['carol']})).status_code == 200


async def _check_tool():
    """The tool exists only in someone's own Wilo chat, and view answers from the same numbers."""
    from open_webui.models.chats import _wilo_chat_id
    from open_webui.models.config import Config

    async with Office() as w:
        tool = await w.offered('manage_target', 'alice', _wilo_chat_id('alice'))
        properties = tool['spec']['parameters']['properties']
        assert set(properties) == {'method', 'team', 'person', 'due_days', 'goal', 'period'}
        assert properties['method']['enum'] == ['view', 'set', 'stop']
        for chat_id in (_wilo_chat_id('bob'), 'another-chat', None):
            assert await w.offered('manage_target', 'alice', chat_id) is None
        await Config.upsert({'wilo.team': ''})
        assert await w.offered('manage_target', 'alice', _wilo_chat_id('alice')) is None
        await Config.upsert({'wilo.team': 'co'})

        w.erp.assign(1, '101', START, 'Belum ditutup')
        w.erp.assign(2, '102', START, 'Milik Bob')
        await w.tool('dina', due_days=0, goal=90)
        await w.check()
        await w.check(MONDAY)
        seen, card = await w.tool('alice', 'view')
        assert card is None and counts(seen['own']['target']['before']) == (0, 1, 0)
        assert seen['own']['late_requests'] == ['Belum ditutup'] and seen['teams_led'] == []
        with patch.object(w.targets, '_LATE_ROWS', 1):
            [team] = (await w.tool('dina', 'view'))[0]['teams_led']
        assert (team['name'], len(team['late']), team['late_count']) == ('Import Ops', 1, 2)
        # Someone Wilo cannot read V3 for is never told that nothing is late.
        await w.sign_in(token={})
        assert (await w.tool('alice', 'view'))[0]['own'].startswith('Unknown')
        # The open dialog repeats its request every few seconds, without everyone's numbers.
        assert 'teams' not in (await w.request('GET', '/chats/wilo/activity', 'dina')).json()


def _check_activity_ids():
    """The home page stops working when two rows share an id, as when an admin adds two people to a team at once."""
    from open_webui.routers.activity import item, person

    team = {'type': 'team', 'id': 'imp', 'title': 'Import Ops'}
    rows = [item('team.added', 5, person('admin'), team, member=person(id)) for id in ('alice', 'bob')]
    assert rows[0]['id'] != rows[1]['id']


async def _check():
    from open_webui.internal.db import async_engine

    for check in (
        _check_people, _check_setting, _check_saving, _check_changes, _check_scores, _check_card_and_brief,
        _check_excluding, _check_lock, _check_tool,
    ):
        await check()
    await async_engine.dispose()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix='open-webui-wilo-targets-') as directory:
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
        _check_deadlines()
        _check_activity_ids()
        asyncio.run(_check())
