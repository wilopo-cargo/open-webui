"""Targets that leaders set for their team, and the scores counted from saved requests. Code counts, never a model."""

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from time import time
from typing import Literal
from uuid import uuid4

from sqlalchemy import select, update

from open_webui.env import V3_URL
from open_webui.internal.db import get_async_db
from open_webui.models.config import Config
from open_webui.models.teams import JOINED, Team, TeamMember, descendant_teams
from open_webui.models.users import User, Users
from open_webui.models.wilo import WiloEmployee, WiloItem, WiloNumber, WiloTarget
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.wilo import WIB

log = logging.getLogger(__name__)

COMPANY_KEY = 'wilo.team'
HOLIDAYS_KEY = 'wilo.holidays'
# Another kind of case needs only a reader that saves wilo_item rows with its own prefix.
SOURCE = 'v3_task'
TASK_URL = V3_URL + '/task/{}/detail'
DAY = timedelta(days=1)
Period = Literal['week', 'month']
_LATE_ROWS = 20  # Enough for the model to answer about one team.
_PERSON_ROWS = 100
MONTHS = 'Jan Feb Mar Apr Mei Jun Jul Agu Sep Okt Nov Des'.split()


def day_text(day: date, today: date) -> str:
    return f'{day.day} {MONTHS[day.month - 1]}' + (f' {day.year}' if day.year != today.year else '')


def age_text(at: float, now: datetime) -> str:
    days = (now.date() - datetime.fromtimestamp(at, WIB).date()).days
    return 'baru hari ini' if days == 0 else 'sejak kemarin' if days == 1 else f'sudah {days} hari'


def period_range(day: date, period: Period) -> tuple[date, date]:
    """The first and last day of the week or month around this day."""
    if period == 'month':
        first = day.replace(day=1)
        return first, (first + 31 * DAY).replace(day=1) - DAY
    first = day - day.weekday() * DAY
    return first, first + 6 * DAY


@dataclass(frozen=True)
class Case:
    """A request that a target covers."""

    item: WiloItem
    due: date
    state: Literal['on_time', 'late', 'unknown', 'waiting', 'excluded']


def tally(cases, first: date, last: date) -> dict:
    """Cases by the day they were due. One that is not due yet is not counted."""
    states = Counter(case.state for case in cases if first <= case.due <= last)
    return {state: states[state] for state in ('on_time', 'late', 'unknown', 'excluded')}


def percent(score: dict) -> int | None:
    """Rounded down, so 94.6% never looks like a goal of 95%."""
    total = score['on_time'] + score['late']
    return 100 * score['on_time'] // total if total else None


@dataclass(frozen=True)
class Company:
    """The company's teams, who is in them, and every saved target in the order they were confirmed."""

    teams: dict[str, Team]
    roles: dict[str, dict[str, str]]
    versions: list[WiloTarget]
    holidays: frozenset[str]
    numbers: list[WiloNumber] = field(default_factory=list)

    def counts_from(self, at: datetime) -> date:
        """The working day a deadline counts from: the next one when something comes in after 17.00 or on a day off."""
        return self._working(at.date() + DAY * (at.hour >= 17))

    def after(self, day: date, days: int) -> date:
        """The day that many working days later."""
        for _ in range(days):
            day = self._working(day + DAY)
        return day

    def chain(self, team_id: str | None) -> list[str]:
        """A team and the teams above it."""
        chain = []
        while team_id in self.teams and team_id not in chain:
            chain.append(team_id)
            team_id = self.teams[team_id].parent_id
        return chain

    def order(self) -> list[str]:
        """The company first, then each team followed by the teams below it."""
        return sorted(self.teams, key=lambda id: [self.teams[up].name.casefold() for up in reversed(self.chain(id))])

    def leads(self, user_id: str, team_id: str) -> bool:
        """Owners of a team and of every team above it. Being an admin is not enough."""
        return any(self.roles.get(user_id, {}).get(id) == 'owner' for id in self.chain(team_id))

    def owners(self, team_id: str) -> list[str]:
        return [id for id, roles in self.roles.items() if roles.get(team_id) == 'owner']

    def above(self, user_id: str) -> list[str]:
        """The team whose leaders supervise this person, and the teams above it. Nobody supervises themselves."""
        chain = self.chain(self.home(user_id))
        while chain and (not (owners := self.owners(chain[0])) or user_id in owners):
            chain = chain[1:]
        return chain

    def supervisors(self, user_id: str) -> list[str]:
        """The leaders of someone's team. For someone who leads that team, those of the team above it."""
        return [id for team_id in self.above(user_id)[:1] for id in self.owners(team_id)]

    def leaders(self, user_id: str) -> set[str]:
        """Someone's supervisors and the leaders of every team above those."""
        return {id for team_id in self.above(user_id) for id in self.owners(team_id)} - {user_id}

    def heads(self) -> list[str]:
        """The leaders of the company and of the divisions right below it."""
        divisions = {id for id in self.teams if len(self.chain(id)) <= 2}
        return [id for id, roles in self.roles.items() if any(roles.get(team) == 'owner' for team in divisions)]

    def division(self, user_id: str) -> str | None:
        """The team right below the company that someone works in, or the company itself for its leaders.

        None for someone in two divisions, or in none.
        """
        roles = self.roles.get(user_id, {})
        chains = {id: self.chain(id) for id in roles}
        divisions = {chain[-2] for chain in chains.values() if len(chain) > 1}
        if company := next((id for id, chain in chains.items() if len(chain) == 1), None):
            if roles[company] == 'owner':
                return company
        return divisions.pop() if len(divisions) == 1 else None

    def home(self, user_id: str) -> str | None:
        """The team someone's requests count for: the lowest one they lead, or else the lowest one they are a member of.

        So someone who leads two teams side by side counts for the team above them.
        """
        roles = self.roles.get(user_id, {})
        for leads in (True, False):
            # Open WebUI adds everyone to the teams above theirs too, and a head can also lead the team above.
            ids = [id for id, role in roles.items() if (role == 'owner') == leads]
            lowest = [id for id in ids if not any(id in self.chain(other)[1:] for other in ids)]
            if len(lowest) == 1:
                return lowest[0]
        return None

    def own(self, team_id: str, day: date) -> WiloTarget | None:
        """The team's own target on that day. The last confirmed version wins."""
        started = [row for row in self.versions if row.team_id == team_id and row.starts_on <= day.isoformat()]
        return started[-1] if started and started[-1].goal is not None else None

    def target(self, team_id: str | None, day: date) -> WiloTarget | None:
        """The target set closest to this team."""
        return next(filter(None, (self.own(id, day) for id in self.chain(team_id))), None)

    def span(self, team_id: str | None, day: date) -> tuple[WiloTarget, date, date] | None:
        """The target on this day, and the days of its week or month that it covers."""
        if not (target := self.target(team_id, day)):
            return None
        first, last = period_range(day, target.period)
        # A month can end in the middle of a week. The days before that belong to the target of that month.
        while self.target(team_id, first) is not target:
            first += DAY
        return target, first, last

    def starts(self, team_id: str, today: date) -> date:
        """A first target starts today. A change waits for the next period, so a running score keeps its target."""
        current = self.target(team_id, today)
        return period_range(today, current.period)[1] + DAY if current else today

    def affected(self, row: WiloTarget) -> list[str]:
        """Whose requests this version decides. A team below that has its own target does not follow it."""
        day, users = date.fromisoformat(row.starts_on), []
        for user_id in self.roles:
            chain = self.chain(self.home(user_id))
            if row.team_id in chain and not any(self.own(id, day) for id in chain[: chain.index(row.team_id)]):
                users.append(user_id)
        return users

    def _working(self, day: date) -> date:
        while day.weekday() == 6 or day.isoformat() in self.holidays:
            day += DAY
        return day

    def cases(self, user_id: str, items, now: datetime) -> list[Case]:
        """The received requests that a target covers, each with its deadline. Callers leave out removed ones."""
        team_id, cases = self.home(user_id), []
        for item in items:
            if not item.source_key.startswith(f'{SOURCE}:'):
                continue
            start = self.counts_from(datetime.fromtimestamp(item.started_at, WIB))
            if not (target := self.target(team_id, start)):
                continue
            due = self.after(start, target.due_days)
            over = datetime.combine(due + DAY, datetime.min.time(), WIB).timestamp()
            if item.excluded_by:
                state = 'excluded'
            elif item.status == 'done':
                state = 'on_time' if item.done_at < over else 'late'
            elif now.timestamp() < over:
                state = 'waiting'
            else:
                # Late only when a check after the deadline still found it open. Until then nobody knows.
                state = 'late' if item.last_seen_at >= over else 'unknown'
            cases.append(Case(item, due, state))
        return cases

    def score(self, team_id: str | None, cases, today: date) -> dict | None:
        """The target of this team with this period's numbers, the previous ones, and a change that is coming."""
        if not (span := self.span(team_id, today)):
            return None
        target, first, last = span
        before, coming = self.span(team_id, first - DAY), self.target(team_id, last + DAY)
        upcoming = {'starts_on': (last + DAY).isoformat(), **(self.view(coming) if coming else {'goal': None})}
        return {
            **self.view(target),
            'now': tally(cases, first, last),
            'before': {**tally(cases, *before[1:]), **self.view(before[0])} if before else None,
            'next': None if coming is target else upcoming,
        }

    def view(self, row: WiloTarget) -> dict:
        return {
            'team': self.teams[row.team_id].name, 'due_days': row.due_days, 'goal': row.goal, 'period': row.period,
            'helps': self.helped(row.helps),
        }

    @property
    def top(self) -> str:
        """The company's own team."""
        return next(id for id, team in self.teams.items() if team.parent_id not in self.teams)

    def helped(self, name: str | None) -> str | None:
        """The company target that another one helps, while it is there. By name, because a change makes a new version."""
        today = datetime.now(WIB).date().isoformat()
        return next((
            row.name for row in self.numbers
            if name and row.team_id == self.top and row.confirmed_by and row.name.casefold() == name.casefold()
            and today <= (row.ends_on or '9999')
        ), None)


async def targets_enabled() -> bool:
    return await Config.get('wilo.requests') == 'on' and bool(await Config.get(COMPANY_KEY))


async def load_company(db) -> Company | None:
    """None while the list or the targets are switched off."""
    config = await Config.get_many('wilo.requests', COMPANY_KEY, HOLIDAYS_KEY, db=db)
    if config.get('wilo.requests') != 'on' or not (company_id := config.get(COMPANY_KEY)):
        return None
    tree = descendant_teams([company_id])
    rows = await db.scalars(select(Team).where(Team.id.in_(select(tree.c.team_id)), Team.archived_at.is_(None)))
    teams = {team.id: team for team in rows}
    if company_id not in teams:
        return None
    roles = defaultdict(dict)
    for team_id, user_id, role in await db.execute(
        select(TeamMember.team_id, TeamMember.user_id, TeamMember.role).where(TeamMember.team_id.in_(teams), JOINED)
    ):
        roles[user_id][team_id] = role
    versions = await db.scalars(
        select(WiloTarget)
        .where(WiloTarget.team_id.in_(teams), WiloTarget.source == SOURCE)
        .order_by(WiloTarget.confirmed_at, WiloTarget.id)
    )
    numbers = await db.scalars(select(WiloNumber).where(WiloNumber.team_id.in_(teams)).order_by(WiloNumber.set_at, WiloNumber.id))
    return Company(teams, dict(roles), list(versions), frozenset(config.get(HOLIDAYS_KEY) or ()), list(numbers))


async def uncounted_people() -> list[str]:
    """People in the company whose requests no team counts, because they are in two teams side by side."""
    async with get_async_db() as db:
        company = await load_company(db)
        if not company:
            return []
        ids = [id for id in company.roles if company.home(id) is None]
        return list(await db.scalars(select(User.name).where(User.id.in_(ids)).order_by(User.name)))


async def names_of(db, user_ids) -> dict[str, str]:
    """Accounts that no longer exist are left out."""
    return dict((await db.execute(select(User.id, User.name).where(User.id.in_(user_ids)))).all())


async def _load_people(db, user_ids) -> tuple[dict, dict, dict]:
    """Their names, last checks and received requests. Accounts that no longer exist are left out."""
    names = await names_of(db, user_ids)
    employees = {row.user_id: row for row in await db.scalars(select(WiloEmployee).where(WiloEmployee.user_id.in_(names)))}
    items = defaultdict(list)
    for item in await db.scalars(
        select(WiloItem)
        .where(WiloItem.user_id.in_(names), WiloItem.source_key.startswith(f'{SOURCE}:'), WiloItem.status != 'removed')
        .order_by(WiloItem.started_at, WiloItem.source_key)
    ):
        items[item.user_id].append(item)
    return names, employees, items


@dataclass(frozen=True)
class Led:
    """The teams someone leads, and the people and requests in them."""

    company: Company
    teams: list[str]
    homes: dict[str, str]
    names: dict[str, str]
    employees: dict[str, WiloEmployee]
    items: dict[str, list[WiloItem]]
    cases: dict[str, list[Case]]
    excluders: dict[str, str]  # Names of the leaders who took a request out of the score.

    def inside(self, team_id: str) -> list[Case]:
        """The cases of a team and the teams below it."""
        return [case for id in self.names if team_id in self.company.chain(self.homes[id]) for case in self.cases[id]]


async def teams_led(user_id: str, now: datetime) -> Led | None:
    async with get_async_db() as db:
        company = await load_company(db)
        led = [id for id in company.order() if company.leads(user_id, id)] if company else []
        return await load_led(db, company, led, now) if led else None


async def load_led(db, company: Company, led: list[str], now: datetime) -> Led:
    homes = {id: home for id in company.roles if (home := company.home(id)) in led}
    names, employees, items = await _load_people(db, homes)
    excluders = await names_of(db, {item.excluded_by for rows in items.values() for item in rows if item.excluded_by})
    cases = {id: company.cases(id, items[id], now) for id in names}
    return Led(company, led, homes, names, employees, items, cases, excluders)


def pick_team(company: Company | None, user_id: str, team: str) -> tuple[str | None, str | None]:
    """The team that a leader means, or what the model should ask. Without a name it is the one they lead themselves."""
    led = [id for id in company.order() if company.leads(user_id, id)] if company else []
    if not led:
        return None, 'This person does not lead a team, so only their leader can change the target.'
    if name := team.strip().casefold():
        chosen = [id for id in led if company.teams[id].name.casefold() == name]
    else:
        chosen = [id for id in led if company.roles[user_id].get(id) == 'owner']
    if len(chosen) != 1:
        return None, f'Ask which team. They lead: {", ".join(company.teams[id].name for id in led)}.'
    return chosen[0], None


async def team_activity(user_id: str, blockers: dict | None) -> dict:
    """Compute the score and its explanation from one authorized snapshot of all the leader's teams."""
    from open_webui.utils.wilo_insights import insights_for

    now = datetime.now(WIB)
    if not (led := await teams_led(user_id, now)):
        return {'teams': [], 'insights': None}
    return {
        'teams': _team_rows(user_id, led, now),
        'insights': await insights_for(user_id, led, blockers['rows'] if blockers else [], now),
    }


async def teams_view(user_id: str) -> list[dict]:
    """The teams this person leads, with each score and the requests behind it. Empty for everyone else."""
    now = datetime.now(WIB)
    led = await teams_led(user_id, now)
    return _team_rows(user_id, led, now) if led else []


def _team_rows(user_id: str, led: Led, now: datetime) -> list[dict]:
    company, homes, names, employees, items, cases = led.company, led.homes, led.names, led.employees, led.items, led.cases

    def rows(chosen):
        """One team's cases for the leader, the earliest deadline first."""
        return [
            {
                'id': case.item.id,
                'title': case.item.title,
                'person': names[case.item.user_id],
                'due': case.due.isoformat(),
                'url': TASK_URL.format(case.item.source_key.partition(':')[2]),
                'done': case.item.status == 'done',
                'excluded_by': led.excluders.get(case.item.excluded_by, 'pimpinan') if case.item.excluded_by else None,
                'why': case.item.excluded_why,
                'may_exclude': user_id in company.leaders(case.item.user_id),
            }
            for case in sorted(chosen, key=lambda case: case.due)
        ]

    teams = []
    for team_id in led.teams:
        score, span = company.score(team_id, led.inside(team_id), now.date()), company.span(team_id, now.date())
        before = company.span(team_id, span[1] - DAY) if span else None
        since = (before or span)[1] if span else None
        people = sorted((id for id in names if homes[id] == team_id), key=lambda id: names[id].casefold())
        own = [case for id in people for case in cases[id]]
        teams.append({
            'id': team_id,
            'name': company.teams[team_id].name,
            'target': score,
            'people': [
                {
                    'id': id,
                    'name': names[id],
                    'checked_at': employees[id].checked_at if id in employees and employees[id].started_at else None,
                    'open': sum(item.status == 'open' for item in items[id]),
                    'score': tally(cases[id], *span[1:]) if span else None,
                }
                for id in people
            ],
            'late': rows(case for case in own if case.item.status == 'open' and case.state == 'late'),
            # What else makes this score or the one before lower, and what a leader left out. An open request that
            # was left out stays here, because it is in no other list.
            'settled': rows(
                case for case in own
                if case.state == 'excluded' and case.item.status == 'open'
                or since and case.due >= since
                and (case.state == 'excluded' or case.state == 'late' and case.item.status == 'done')
            ),
        })
    return teams


async def person_view(user_id: str, name: str) -> dict:
    """Every request behind one person's score, for a leader: this period, the one before, and what is still open."""
    now, wanted = datetime.now(WIB), name.strip().casefold()
    led = await teams_led(user_id, now)
    known = {id: name.casefold() for id, name in led.names.items()} if led else {}
    found = [id for id in known if known[id] == wanted] or [id for id in known if wanted in known[id]]
    if len(found) != 1:
        return {
            'error': 'Several people match. Ask which one they mean.' if found else
            'Nobody with this name works in a team they lead. It can be a customer, or someone in another team.',
            'found': [led.names[id] for id in found],
        }
    [id] = found
    company, employee, cases = led.company, led.employees.get(id), {case.item.id: case for case in led.cases[id]}
    span = company.span(led.homes[id], now.date())
    before = company.span(led.homes[id], span[1] - DAY) if span else None
    # Without a target there is no period, so this week and the one before.
    since = (before or span)[1] if span else period_range(now.date(), 'week')[0] - 7 * DAY
    rows = []
    for item in led.items[id]:
        case, came = cases.get(item.id), datetime.fromtimestamp(item.started_at, WIB)
        done = datetime.fromtimestamp(item.done_at, WIB) if item.status == 'done' else None
        if not done or max(done.date(), case.due if case else done.date()) >= since:
            rows.append({
                'title': item.title, 'url': TASK_URL.format(item.source_key.partition(':')[2]),
                'came_in': came.date().isoformat(), 'due': case.due.isoformat() if case else None,
                'done': done.strftime('%Y-%m-%d %H:%M') if done else None,
                'state': case.state if case else 'done' if done else 'open',
            })
    return {
        'person': led.names[id], 'team': company.teams[led.homes[id]].name,
        'target': company.view(span[0]) if span else None,
        'this_period': tally(cases.values(), *span[1:]) if span else None,
        'period_before': tally(cases.values(), *before[1:]) if before else None,
        'v3_read_at': datetime.fromtimestamp(employee.checked_at, WIB).strftime('%Y-%m-%d %H:%M')
        if employee and employee.checked_at else None,
        'requests_since': since.isoformat(), 'requests': rows[-_PERSON_ROWS:], 'requests_count': len(rows),
    }


async def exclude_case(user_id: str, item_id: str, why: str | None) -> bool | None:
    """Take a late request out of the score, with a reason its owner reads. Without a reason it counts again.

    None when it is not theirs to decide: only leaders above the owner can. False when it changed meanwhile.
    """
    async with get_async_db() as db:
        company = await load_company(db)
        item = await db.get(WiloItem, item_id) if company else None
        if not item or item.status == 'removed' or user_id not in company.leaders(item.user_id):
            return None
        states = [case.state for case in company.cases(item.user_id, [item], datetime.now(WIB))]
        if states != ['excluded' if why is None else 'late']:
            return False
        # Two leaders can decide at the same moment. The first one counts.
        still = WiloItem.excluded_by.is_not(None) if why is None else WiloItem.excluded_by.is_(None)
        changed = await db.execute(
            update(WiloItem)
            .where(WiloItem.id == item_id, still)
            .values(excluded_by=None if why is None else user_id, excluded_why=why)
        )
        await db.commit()
    return bool(changed.rowcount)


def _promise(due_days: int, goal: int, period: Period) -> str:
    within = f'dalam {due_days} hari kerja' if due_days else 'di hari yang sama'
    return f'selesai {within}, minimal {goal}% tepat waktu, dihitung per {"bulan" if period == "month" else "minggu"}'


def _after(company: Company, row: WiloTarget) -> str:
    """The target of a team above that takes over when this one ends."""
    above = company.target(company.teams[row.team_id].parent_id, date.fromisoformat(row.starts_on))
    return (
        f' Setelah itu tim ini ikut target {company.teams[above.team_id].name}: '
        f'{_promise(above.due_days, above.goal, above.period)}.'
    ) if above else ''


def announcement(company: Company, row: WiloTarget, leader: str, today: date) -> str:
    """What the team hears about a new, changed or ended target."""
    team, start = company.teams[row.team_id].name, date.fromisoformat(row.starts_on)
    if row.goal is None:
        return f'{leader} menghentikan target tim {team} mulai {day_text(start, today)}.{_after(company, row)}'
    return (
        f'{leader} menetapkan target tim {team}: permintaan di V3 {_promise(row.due_days, row.goal, row.period)}. '
        f'Berlaku untuk permintaan yang masuk mulai {day_text(start, today)}.'
    )


async def target_news(db, company: Company, user_id: str, since: float, today: date) -> list[str]:
    """Targets confirmed since then that decide this person's requests. For each start day, the last word counts."""
    last = {(row.team_id, row.starts_on): row for row in company.versions}
    news = [row for row in last.values() if row.confirmed_at >= since and user_id in company.affected(row)]
    names = await names_of(db, {row.confirmed_by for row in news})
    return [announcement(company, row, names.get(row.confirmed_by, 'Pimpinan tim'), today) for row in news]


def confirm_card(header: str, question: str, *options: tuple[str, str]) -> dict:
    """A card with one question. Nothing happens unless the person taps its first button."""
    return {
        'questions': [{
            'id': 'confirm',
            'header': header,
            'question': question,
            'options': [{'label': label, 'description': description} for label, description in options],
            'allow_other': False,
            'recommended': False,  # The person decides. Wilo only shows what would happen.
        }],
        'allow_other': False,
        'timeout_ms': 240_000,
    }


async def tapped(ask, card: dict) -> str | None:
    """Show the card and wait. The label of the tapped button, or None: typed text never counts as a tap."""
    answer = await ask({'type': 'request:user_input', 'data': card})
    answers = answer.get('answers') if isinstance(answer, dict) and answer.get('status') == 'answered' else None
    choice = (answers or {}).get('confirm')
    index = choice.get('option_index') if isinstance(choice, dict) else None
    labels = [option['label'] for option in card['questions'][0]['options']]
    return labels[index] if type(index) is int and 0 <= index < len(labels) else None


async def _card(company: Company, db, row: WiloTarget, today: date) -> dict:
    """What the leader confirms. It comes from checked values and saved requests, not from the model's words."""
    team, start = company.teams[row.team_id].name, date.fromisoformat(row.starts_on)
    current = company.target(row.team_id, today)
    people = company.affected(row)
    others = len(set(people) - {row.confirmed_by})
    parts = []
    if row.goal is None:
        parts.append(f'Target tim {team} berhenti mulai {day_text(start, today)}.{_after(company, row)}')
    else:
        parts.append(
            f'Permintaan di V3 {_promise(row.due_days, row.goal, row.period)}. '
            f'Berlaku untuk permintaan yang masuk mulai {day_text(start, today)}.'
        )
        if current:
            parts.append(f'Sekarang: {_promise(current.due_days, current.goal, current.period)}.')
        names, _, items = await _load_people(db, people)
        # How the saved requests would have scored if this had always been their target, to help choose a fair deadline.
        always = WiloTarget(
            team_id=row.team_id, due_days=row.due_days, goal=row.goal, period=row.period, starts_on='', confirmed_by=''
        )
        tried = replace(company, versions=[always])
        states = Counter(case.state for id in names for case in tried.cases(id, items[id], datetime.now(WIB)))
        if total := states['on_time'] + states['late']:
            parts.append(
                f'Dengan target ini, {states["on_time"]} dari {total} permintaan yang sudah tercatat tepat waktu '
                f'({100 * states["on_time"] // total}%).'
            )
    told = (
        f'Berlaku untuk {others} orang lain. Wilo memberi tahu mereka.' if others
        else 'Belum ada orang lain yang ikut target ini.'
    )
    return confirm_card(f'Target tim {team}', ' '.join(parts), ('Simpan', told), ('Jangan', 'Tidak ada yang berubah.'))


async def _save_target(user_id: str, row: WiloTarget) -> set[str] | None:
    """Save a confirmed target and return who was notified.

    None when the leader lost the team meanwhile, or when the target would now start on another day: that day passed,
    or a co-leader was first.
    """
    from open_webui.models.notifications import emit_changes, insert_notifications

    today = datetime.now(WIB).date()
    async with get_async_db() as db:
        company = await load_company(db)
        if not company or not company.leads(user_id, row.team_id):
            return None
        if row.starts_on != company.starts(row.team_id, today).isoformat():
            return None
        row.confirmed_at = int(time())
        company.versions.append(row)
        leader = await db.scalar(select(User.name).where(User.id == user_id)) or 'Pimpinan tim'
        told = await insert_notifications(
            recipients={id: 'system.announcement' for id in company.affected(row) if id != user_id},
            event_key=f'wilo.target:{row.id}',
            data={'message': f'{announcement(company, row, leader, today)} Skormu ada di Aktivitas Wilo.'},
            db=db,
        )
        db.add(row)
        await db.commit()
    await emit_changes(told)
    return told


async def manage_target(
    method: Literal['view', 'set', 'stop'],
    team: str = '',
    person: str = '',
    due_days: int | None = None,
    goal: int | None = None,
    period: Literal['week', 'month'] | None = None,
    __request__=None,
    __user__: dict = None,
    __event_call__: callable = None,
) -> str:
    """
    View or change the targets leaders set for their team, and the scores counted from V3.
    Use view for every question about targets, deadlines or scores, and when a leader asks how someone or a team is
    doing: their activity, follow-ups or work, what is done and what was missed, or a recap of it. A name in such a
    question is a colleague, so give it as person here before you look for a customer with that name. Don't ask what
    they mean first. Answer with how many requests came in, how many are done and which ones are late.
    Call it again for every such question, also when you answered it before. The numbers change during the day.
    A target means: requests that V3 assigns to the team are closed within a number of working days.
    set and stop work only for someone who leads the team. They show the leader a card, and nothing changes
    until the leader taps Simpan there. So do not ask for confirmation yourself.
    If the leader did not say how many working days or which percentage, ask first. Never choose them yourself.

    :param method: view, set or stop
    :param team: The team's name. Empty means the one team this person leads
    :param person: For view. The name of someone in a team this person leads, for every request behind their score
    :param due_days: For set. Working days allowed for a request, a whole number from 0 to 30. 0 means the day it came in
    :param goal: For set. The percentage of requests that must be on time, a whole number from 1 to 100
    :param period: For set. Count the score per week or per month. Empty keeps the current one, or week for a first target
    :return: JSON with the person's own target and late requests, and the teams they lead, or what happened to the change
    """
    try:
        return JSONCodec.dumps(
            await person_view(__user__['id'], person) if method == 'view' and person.strip() else
            await _manage_target(method, team, due_days, goal, period, __request__, __user__['id'], __event_call__),
            ensure_ascii=False,
        )
    except Exception as error:
        log.warning('Wilo target tool failed: %s', type(error).__name__)
        return JSONCodec.dumps({'error': 'Something went wrong. Nothing was changed.'})


async def _manage_target(method, team, due_days, goal, period, request, user_id, ask) -> dict:
    from open_webui.utils.models import get_available_wilo_model
    from open_webui.utils.wilo_numbers import numbers_view
    from open_webui.utils.wilo_work import requests_view

    today = datetime.now(WIB).date()
    if method == 'view':
        user = await Users.get_user_by_id(user_id)
        view = await requests_view(user, await get_available_wilo_model(request, user))
        return {
            'today': today.isoformat(),
            'own': {
                'target': view['target'], 'late_requests': [row['title'] for row in view['open'] if row['late']],
            } if view and view['listed'] else (
                'Unknown, because Wilo has not read V3 for this person lately. They need ERP connected in this chat, '
                'and Wilo must not be paused.'
            ),
            'teams_led': [
                {
                    **{key: value for key, value in team.items() if key != 'settled'},
                    'late': team['late'][:_LATE_ROWS], 'late_count': len(team['late']),
                }
                for team in await teams_view(user_id)
            ],
            # Targets for a number, and which ones help a company target.
            'number_targets': await numbers_view(user_id),
        }
    if method not in ('set', 'stop'):
        return {'error': 'Use view, set or stop.'}

    async with get_async_db() as db:
        company = await load_company(db)
        team_id, problem = pick_team(company, user_id, team)
        if problem:
            return {'error': problem}
        starts_on = company.starts(team_id, today)
        if method == 'stop':
            if not (current := company.own(team_id, starts_on)):
                return {'error': 'This team has no target of its own.'}
            due_days, goal, period = current.due_days, None, current.period
        elif type(due_days) is not int or type(goal) is not int or not 0 <= due_days <= 30 or not 1 <= goal <= 100:
            return {'error': 'Ask for whole numbers: working days from 0 to 30, and the percentage on time from 1 to 100.'}
        elif period not in ('week', 'month', None):
            return {'error': 'Use week or month for the period.'}
        elif not period:
            current = company.target(team_id, starts_on)
            period = current.period if current else 'week'
        row = WiloTarget(
            id=str(uuid4()), team_id=team_id, source=SOURCE, due_days=due_days, goal=goal, period=period,
            starts_on=starts_on.isoformat(), confirmed_by=user_id, confirmed_at=int(time()),
            helps=before.helps if (before := company.own(team_id, starts_on)) else None,
        )
        card = await _card(company, db, row, today)
    if ask is None:
        return {'error': 'Changing a target needs the chat to be open in a browser.'}

    if await tapped(ask, card) != 'Simpan':
        return {'saved': False, 'reason': 'The leader did not tap Simpan. Nothing changed, and the card is closed.'}
    if (told := await _save_target(user_id, row)) is None:
        return {'saved': False, 'reason': 'Something changed while the card was open. Look at the target again first.'}
    return {
        'saved': True, 'team': company.teams[team_id].name, 'starts_on': row.starts_on, 'people_notified': len(told),
    }
