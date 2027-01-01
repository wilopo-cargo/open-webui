"""Targets for a number that V3 or a Google Sheet already holds. Code reads and compares it, never a model."""

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import delete, select, text, update

from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat, _wilo_chat_id
from open_webui.models.teams import Team
from open_webui.models.users import Users
from open_webui.models.wilo import WiloNumber, WiloTarget
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.wilo import WIB, _eligible_servers, _owner_model, _read, _resolve_grant, literal_text
from open_webui.utils.wilo_blockers import BlockerChanged, BlockerError, _listed, shareable
from open_webui.utils.wilo_push import send_native_push
from open_webui.utils.wilo_targets import (
    DAY, MONTHS, Company, confirm_card, day_text, load_company, load_led, names_of, percent, period_range, pick_team,
    tally, tapped,
)

log = logging.getLogger(__name__)

READ_SECONDS = 3 * 3600
RETRY_SECONDS = 1800
_LATE = 7 * DAY  # In the first days of a new week or month, V3 still gets corrections for the one before.
_KEEP = 14  # Weeks or months.
_SHEET = re.compile(r'https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{20,100})(?:[/?#].*)?')
# With its tab. Without one, Google reads whichever tab happens to be the first.
_CELL = re.compile(r'[^!]{1,100}!\$?[A-Z]{1,3}\$?[1-9]\d{0,6}(?::\$?[A-Z]{1,3}(?:\$?[1-9]\d{0,6})?)?', re.IGNORECASE)
_SHOWN = re.compile(
    r'(\()?\s*(-)?\s*(?P<money>Rp\.?|IDR)?\s*(-)?\s*(?P<digits>\d[\d.,]*)\s*(?P<after>%|[A-Za-z]{1,12}[23²³]?)?\s*\)?',
    re.IGNORECASE,
)
_SCALES = frozenset(
    'k rb ribu ribuan jt juta jutaan m mn mln mio mil mill million miliar miliaran milyar mlr b bn bio billion '
    't tn tr trio triliun trilyun'.split()
)
_CHANGED = 'Something changed while the card was open. Look at the targets again first.'
Problem = Literal['sign_in', 'access', 'names', 'source', 'cell', 'number', 'ambiguous', 'paused']


class NumberError(Exception):
    """Why a number cannot be read."""

    def __init__(self, problem: Problem):
        super().__init__(problem)
        self.problem = problem


class _Column(BaseModel):
    unit: str = ''


class _Total(BaseModel):
    """What V3 answers to one measure without groups."""

    columns: list[_Column] = Field(min_length=1, max_length=1)
    rows: list[list[Decimal | None]] = Field(max_length=1)
    scope: Literal['all_customers', 'assigned_customers']


def _dated(source: dict) -> bool:
    """Whether the number belongs to a week or month. A cell, and what is unpaid now, are only known for today."""
    return 'dataset' in source and source.get('date_basis') != 'current_receivables'


def _digits(text: str, comma: bool) -> Decimal | None:
    """Digits written with decimals after a comma (1.250,5) or after a point (1,250.5)."""
    thousands, point = '.,' if comma else ',.'
    pattern = rf'(?:\d{{1,3}}(?:\{thousands}\d{{3}})+|\d+)(?:\{point}\d+)?'
    return Decimal(text.replace(thousands, '').replace(point, '.')) if re.fullmatch(pattern, text) else None


def cell_number(text: str, comma: bool | None) -> tuple[Decimal, bool | None, str]:
    """The number in a cell as Google shows it, such as "Rp 1.250.000" or "32,5%", how its decimals are written, and
    what stands after it.

    1.250 can mean two things. comma is what the leader or an earlier number said about it. Without that it is refused,
    because a wrong guess would be a thousand times off.
    """
    match = _SHOWN.fullmatch(text.strip())
    after = (match['after'] or '').casefold() if match else ''
    # Rp 1,2 M is a rounded number, and M can also mean a million.
    if not match or after in _SCALES or match['money'] and after not in ('', 'idr', 'rupiah'):
        raise NumberError('number')
    found = {style: value for style in (True, False) if (value := _digits(match['digits'], style)) is not None}
    if not found:
        raise NumberError('number')
    if len(found) == 1:
        [(comma, value)] = found.items()
    elif found[True] == found[False]:
        value = found[True]
    elif comma is None:
        raise NumberError('ambiguous')
    else:
        value = found[comma]
    return -value if match[1] or match[2] or match[4] else value, comma, after


async def _read_v3(request, user, model, source: dict, spans: list[tuple[date, date]]) -> tuple[list, str, bool]:
    from open_webui.utils.mcp.client import MCPConnectionHTTPError
    from open_webui.utils.tools import MCPAuthRequiredError, connect_mcp_server
    from open_webui.utils.wilo_work import _erp_sign_in

    connection = (await _eligible_servers(user, model, ('erp',))).get('erp')
    if not connection:
        raise NumberError('sign_in')
    try:
        connected = await connect_mcp_server(request, connection['info']['id'], user, {})
    except MCPAuthRequiredError:
        raise NumberError('source' if await _erp_sign_in(user, model) else 'sign_in') from None
    except MCPConnectionHTTPError:
        raise NumberError('access') from None
    if not connected:
        raise NumberError('access')
    client, specs = connected
    totals = []
    try:
        # ERP lists only the tools this person's V3 permissions allow.
        if not any(spec['name'] == 'query_dataset' for spec in specs):
            raise NumberError('access')
        for first, last in spans:
            result = await client.call_tool_raw('query_dataset', {
                **{key: source[key] for key in ('dataset', 'filters', 'date_basis') if source.get(key)},
                'measures': [source['measure']],
                **({'date_range': {'from': first.isoformat(), 'to': last.isoformat()}} if _dated(source) else {}),
            })
            if result.get('isError'):
                why = ' '.join(str(part.get('text')) for part in result.get('content') or ())
                raise NumberError({'not permitted': 'access', 'invalid parameters': 'names'}.get(why, 'source'))
            totals.append(_Total.model_validate(result.get('structuredContent')))
    finally:
        await client.disconnect()
    # V3 sends an empty value for an average of nothing. That is not zero days.
    values = [total.rows[0][0] if total.rows else None for total in totals]
    return values, totals[0].columns[0].unit, any(total.scope == 'assigned_customers' for total in totals)


async def _read_cell(request, user, model, source: dict) -> str:
    """The cell, or the last filled one of a column in which each week or month adds a row."""
    connection = (await _eligible_servers(user, model, ('googlesheets',))).get('googlesheets')
    if not connection:
        raise NumberError('sign_in')
    grant = await _resolve_grant(request, user, 'googlesheets', connection) or {}
    if 'access_token' not in grant:
        raise NumberError('sign_in' if grant.get('action') else 'source')
    try:
        data = await _read(grant, 'googlesheets', {'spreadsheetId': source['sheet'], 'range': source['cell']})
    except ValueError:
        raise NumberError('source') from None
    rows = data.get('values') or []
    if any(len(row) > 1 for row in rows):
        raise NumberError('cell')
    filled = [str(row[0]) for row in rows if row and str(row[0]).strip()]
    if not filled:
        raise NumberError('number')
    return filled[-1]


async def _read_number(request, user, model, source: dict, period: str, day: date, *, before: bool) -> dict:
    """The number of the week or month around this day, and with before also the one of the week or month before it."""
    first, last = period_range(day, period)
    async with asyncio.timeout(60):
        if 'sheet' in source:
            text = await _read_cell(request, user, model, source)
            value, comma, after = cell_number(text, source.get('comma'))
            return {
                'readings': _dates({first: value}), 'partial': False, 'source': {**source, 'comma': comma, 'after': after},
                'unit': 'IDR' if re.search(r'Rp|IDR|rupiah', text, re.IGNORECASE) else '%' if '%' in text else '',
            }
        spans = [(first, last)] + [period_range(first - DAY, period)] * (before and _dated(source))
        values, unit, partial = await _read_v3(request, user, model, source, spans)
        found = {start: value for (start, _), value in zip(spans, values)}
        return {'readings': _dates(found), 'partial': partial, 'source': source, 'unit': unit}


def _dates(values: dict[date, Decimal | None]) -> dict:
    return {first.isoformat(): None if value is None else str(value) for first, value in values.items()}


def shown(value: Decimal | str, unit: str) -> str:
    """1250000.5 becomes Rp 1.250.000,5."""
    whole, _, cents = f'{Decimal(value):,.2f}'.partition('.')
    text = whole.replace(',', '.') + (f',{cents.rstrip("0")}' if cents.strip('0') else '')
    return f'Rp {text}' if unit == 'IDR' else f'{text}%' if unit == '%' else f'{text} {unit}'.rstrip()


def _goal(row: WiloNumber) -> str:
    return f'{"minimal" if row.at_least else "maksimal"} {shown(row.goal, row.unit)}'


def _reached(row: WiloNumber, value: str) -> bool:
    return Decimal(value) >= Decimal(row.goal) if row.at_least else Decimal(value) <= Decimal(row.goal)


def _runs(row: WiloNumber, day: date) -> bool:
    return bool(row.confirmed_by) and row.starts_on <= day.isoformat() <= (row.ends_on or '9999')


def _around(row: WiloNumber, day: date) -> tuple[str | None, str | None, date, date]:
    """The numbers of the week or month around this day and of the one before it, and when those begin.

    When nobody could read either, the one before is the newest there is.
    """
    first = period_range(day, row.period)[0]
    before = period_range(first - DAY, row.period)[0]
    value, earlier = row.readings.get(first.isoformat()), row.readings.get(before.isoformat())
    if not value and not earlier and (older := max((start for start in row.readings if start < before.isoformat()), default=None)):
        earlier, before = row.readings[older], date.fromisoformat(older)
    return value, earlier, first, before


def _versions(company: Company, team_id: str, name: str, today: date) -> list[WiloNumber]:
    """What runs under this name and what will, the newest last. A change waits for the next week or month."""
    return sorted((
        row for row in company.numbers
        if row.team_id == team_id and row.confirmed_by and row.name.casefold() == name.strip().casefold()
        and today.isoformat() <= (row.ends_on or '9999')
    ), key=lambda row: row.starts_on)


def _state(versions: list[WiloNumber]) -> list[tuple]:
    """What someone saw on their card. When this changed meanwhile, they have to look again."""
    return [(row.id, row.ends_on) for row in versions]


def _names(company: Company, team_id: str, today: date) -> str:
    rows = [row for row in company.numbers if row.team_id == team_id]
    return _listed(sorted({row.name for row in rows if _versions(company, team_id, row.name, today)})) or 'none'


def _starts(versions: list[WiloNumber], today: date) -> date:
    """A first target counts this week or month. A change waits for the next one, so a running number keeps its goal."""
    # Setting it again is the only repair for these two, so that cannot wait for a month.
    if not versions or any(row.problem in ('access', 'ambiguous') for row in versions):
        return today
    start = date.fromisoformat(versions[-1].starts_on)
    if start > today:
        return start
    after = [period_range(today, versions[-1].period)[1]] + [date.fromisoformat(row.ends_on) for row in versions if row.ends_on]
    return min(after) + DAY


async def _end(db, versions: list[WiloNumber], last: date) -> None:
    """The last day of what runs under one name. What would only start after it never does."""
    for row in versions:
        if row.starts_on > last.isoformat():
            await db.execute(delete(WiloNumber).where(WiloNumber.id == row.id))
        else:
            await db.execute(update(WiloNumber).where(WiloNumber.id == row.id).values(ends_on=last.isoformat()))


@asynccontextmanager
async def _changing(team_id: str):
    """One change at a time per team, so two taps at once cannot leave two targets under one name."""
    async with get_async_db() as db:
        if db.bind.dialect.name == 'sqlite':
            await db.execute(text('BEGIN IMMEDIATE'))
        await db.execute(select(Team.id).where(Team.id == team_id).with_for_update(key_share=True))
        yield db


def _may_set(company: Company, user_id: str, team_id: str) -> bool:
    """Leaders set the numbers of their teams. The head of a division can also propose one for the company."""
    return company.leads(user_id, team_id) or team_id == company.top and user_id in company.heads()


def _reads(company: Company, user_id: str, row: WiloNumber) -> bool:
    """A company number is for the heads of divisions, and so is what helps it. The rest is for that team and up."""
    if row.team_id == company.top or company.helped(row.helps) and user_id in company.heads():
        return user_id in company.heads()
    return company.leads(user_id, row.team_id) or _inside(company, user_id, row.team_id)


def _inside(company: Company, user_id: str, team_id: str) -> bool:
    return any(team_id in company.chain(id) for id in company.roles.get(user_id, {}))


def _origin(row: WiloNumber) -> tuple[str, str | None]:
    """Where the number comes from, and a link to it."""
    if sheet := row.source.get('sheet'):
        return f'Google Sheets, {row.source["cell"]}', f'https://docs.google.com/spreadsheets/d/{sheet}/edit'
    filters = '; '.join(f'{part["field"]}: {", ".join(part["values"])}' for part in row.source.get('filters') or ())
    return f'V3, {row.source["dataset"]}, {row.source["measure"]}' + (f' ({filters})' if filters else ''), None


def _why_not(row: WiloNumber, who: str) -> str | None:
    """Why the last try failed, and who can do something about it."""
    app = 'Google Sheets' if 'sheet' in row.source else 'ERP'
    return row.problem and {
        'sign_in': f'{who} perlu menyambungkan {app} lagi di chat Wilo.',
        'access': f'{who} sudah tidak bisa membaca angka ini. Pimpinannya perlu menetapkan lagi target ini.',
        'paused': f'Wilo {who} sedang dijeda, jadi angka ini tidak dibaca.',
        'cell': 'Selnya tidak berisi satu angka lagi.',
        'number': 'Selnya tidak berisi satu angka lagi.',
        'ambiguous': 'Angkanya bisa dibaca dengan dua cara. Pimpinannya perlu menetapkan lagi target ini.',
    }.get(row.problem, f'{app} belum bisa dibaca.')


async def _helpers(db, company: Company, day: date, now: datetime) -> dict[str, list[dict]]:
    """By company target, each team that helps it and how that target does in the week or month around this day."""
    helpers = {}
    for row in company.numbers:
        if row.helps and _runs(row, day):
            value = _around(row, day)[0]
            result = f'{shown(value, row.unit)} ({_goal(row)})' if value else 'belum terbaca'
            helpers.setdefault(row.helps.casefold(), []).append(
                {'team': company.teams[row.team_id].name, 'target': row.name, 'result': result}
            )
    on_time = [id for id in company.order() if (own := company.own(id, day)) and own.helps]
    if on_time:
        inside = [id for id in company.teams if not set(on_time).isdisjoint(company.chain(id))]
        led = await load_led(db, company, inside, now)
        for team_id in on_time:
            target, first, last = company.span(team_id, day)
            reached = percent(tally(led.inside(team_id), first, last))
            result = 'belum ada yang jatuh tempo' if reached is None else f'{reached}% tepat waktu (minimal {target.goal}%)'
            helpers.setdefault(target.helps.casefold(), []).append(
                {'team': company.teams[team_id].name, 'target': '', 'result': result}
            )
    return helpers


def _helper(helper: dict, clean=str) -> str:
    return f'{clean(helper["team"])}: {clean(" ".join(filter(None, (helper["target"], helper["result"]))))}'


async def numbers_view(user_id: str) -> list[dict]:
    """The number targets this person may read, the company's first. Empty while targets are switched off."""
    now = datetime.now(WIB)
    today = now.date()
    async with get_async_db() as db:
        if not (company := await load_company(db)):
            return []
        decides = company.leads(user_id, company.top)

        def visible(row: WiloNumber) -> bool:
            if not row.confirmed_by:
                return decides or row.set_by == user_id and _may_set(company, user_id, row.team_id)
            # The last number stays for a week after the end, unless a new version took its place.
            ended = (row.ends_on or '9999') < today.isoformat()
            return _reads(company, user_id, row) and not (ended and (
                row.ends_on < (today - _LATE).isoformat() or _versions(company, row.team_id, row.name, today)
            ))

        rows = [row for row in company.numbers if visible(row)]
        names = await names_of(db, {row.set_by for row in rows})
        helpers = await _helpers(db, company, today, now) if any(row.team_id == company.top for row in rows) else {}
    order = {id: number for number, id in enumerate(company.order())}
    view = []
    for row in sorted(rows, key=lambda row: (order[row.team_id], row.name.casefold(), row.starts_on)):
        ended = row.ends_on and row.ends_on < today.isoformat()
        value, earlier, first, before = _around(row, date.fromisoformat(row.ends_on) if ended else today)
        who = names.get(row.set_by, 'Orang yang menetapkannya')
        origin, url = _origin(row)
        helped_by = helpers.get(row.name.casefold(), []) if row.team_id == company.top and row.confirmed_by else []
        view.append({
            'id': row.id,
            'name': row.name,
            'team': company.teams[row.team_id].name,
            'company': row.team_id == company.top,
            'goal': _goal(row),
            'now': f'{shown(value, row.unit)} {_when(row, first, not ended)}' if value else None,
            'reached': _reached(row, value) if value else None,
            'before': f'{shown(earlier, row.unit)} {_when(row, before, False)}' if earlier else None,
            'period': row.period,
            'from': origin,
            'url': url,
            'partial': row.partial,
            'set_by': who,
            'read_at': row.read_at,
            'problem': _why_not(row, who),
            'starts_on': row.starts_on if row.starts_on > today.isoformat() else None,
            'ends_on': row.ends_on,
            'helps': company.helped(row.helps),
            'helped_by': [_helper(helper) for helper in helped_by],
            'waiting': not row.confirmed_by,
            'may_confirm': decides and not row.confirmed_by,
        })
    return view


def _when(row: WiloNumber, first: date, running: bool) -> str:
    """The end of a sentence: which week or month a number is about."""
    if not _dated(row.source):
        return 'sekarang' if running else 'terakhir dibaca'
    if row.period == 'month':
        return f'{"sejauh ini " if running else ""}di bulan {MONTHS[first.month - 1]}'
    return 'sejauh ini minggu ini' if running else f'di minggu {first.day} {MONTHS[first.month - 1]}'


async def numbers_week(user_id: str, sunday: date, now: datetime) -> tuple[list[str], list[str], list[dict]]:
    """For Monday: lines for the company and for the teams this person leads, and what Wilo's note can be about."""
    async with get_async_db() as db:
        if not (company := await load_company(db)):
            return [], [], []
        rows = [
            row for row in company.numbers
            if _runs(row, sunday) and (
                company.leads(user_id, row.team_id) or row.team_id == company.top and user_id in company.heads()
            )
        ]
        helpers = await _helpers(db, company, sunday, now) if any(row.team_id == company.top for row in rows) else {}
    whole, teams, missed = [], [], []
    for row in rows:
        value, earlier, first, before = _around(row, sunday)
        top, team = row.team_id == company.top, company.teams[row.team_id].name
        helped_by = helpers.get(row.name.casefold(), []) if top else []
        (whole if top else teams).append(' '.join(filter(None, (
            f'{literal_text(row.name if top else f"{team}, {row.name}")}:',
            f'{shown(value, row.unit)} {_when(row, first, False)}, targetnya {_goal(row)}.' if value
            else f'belum terbaca, targetnya {_goal(row)}.',
            value and earlier and f'{shown(earlier, row.unit)} {_when(row, before, False)}.' if _dated(row.source)
            else value and earlier and f'{"Bulan" if row.period == "month" else "Minggu"} sebelumnya {shown(earlier, row.unit)}.',
            helped_by and f'Dibantu {_listed([_helper(helper, literal_text) for helper in helped_by])}.',
        ))))
        # Too low in the middle of a month says nothing yet. Too high does.
        over = not _dated(row.source) or period_range(sunday, row.period)[1] <= sunday
        judged = [value] if over or not row.at_least else []
        # A month that ended this week was still open on the Monday before.
        if _dated(row.source) and first > sunday - 6 * DAY and _runs(row, first - DAY):
            judged.append(earlier)
        if short := next((number for number in judged if number and not _reached(row, number)), None):
            missed.append({
                'target': row.name, 'team': team, 'number': shown(short, row.unit), 'goal': _goal(row), 'helped_by': helped_by,
            })
    return whole, teams, missed


def waiting_proposals(company: Company, user_id: str) -> str | None:
    """Leaders of the company hear in the morning what waits for them."""
    waiting = sum(not row.confirmed_by for row in company.numbers)
    if not waiting or not company.leads(user_id, company.top):
        return None
    return f'Ada {waiting} usulan target perusahaan yang menunggu persetujuanmu di Aktivitas.'


_reading = asyncio.Lock()


async def read_due_numbers(app) -> None:
    """Read each running number a few times a day, one after another, as the person who set it up."""
    from open_webui.utils.automations import _build_request

    now = datetime.now(WIB)
    if _reading.locked() or now.weekday() == 6 or not 7 <= now.hour < 18:
        return
    today = now.date()
    try:
        async with _reading:
            async with get_async_db() as db:
                company = await load_company(db)
            for row in company.numbers if company else ():
                ended = (row.ends_on or '9999') < today.isoformat()
                # V3 still gets corrections after a goal ended. A cell would show the next week or month by then.
                if not row.confirmed_by or ended and not (_dated(row.source) and row.ends_on >= (today - _LATE).isoformat()):
                    continue
                if row.next_read_at <= time() and await _claim(row.id):
                    await _refresh(_build_request(app), row, date.fromisoformat(row.ends_on) if ended else today)
    except Exception:
        log.warning('Wilo number check failed')


async def _claim(number_id: str) -> bool:
    now = int(time())
    async with get_async_db() as db:
        claimed = await db.execute(
            update(WiloNumber)
            .where(WiloNumber.id == number_id, WiloNumber.next_read_at <= now)
            .values(next_read_at=now + READ_SECONDS)
        )
        await db.commit()
    return bool(claimed.rowcount)


async def _refresh(request, row: WiloNumber, day: date) -> None:
    async with get_async_db() as db:
        due = await db.scalar(select(Chat.wilo_next_brief_at).where(Chat.id == _wilo_chat_id(row.set_by)))
        company = await load_company(db)  # A run takes a while, and someone can lose their team meanwhile.
    try:
        if due is not None and due <= 0:
            raise NumberError('paused')  # That stops everything Wilo does with their access.
        user, model = await _owner_model(request, row.set_by)
        if not model or due is None or not company or not _may_set(company, row.set_by, row.team_id):
            raise NumberError('access')
        # Also the week or month before, while V3 still corrects it, or when nobody could read it after it ended.
        read_on = datetime.fromtimestamp(row.read_at, WIB).date()
        early = min(day, read_on) - period_range(day, row.period)[0] < _LATE
        found = await _read_number(request, user, model, row.source, row.period, day, before=early)
        # A cell can lose its % or get shortened, and V3 can change a unit. Then the goal means something else.
        if (found['unit'] != row.unit) if 'dataset' in row.source else found['source']['after'] != row.source['after']:
            raise NumberError('number')
        readings = {start: value for start, value in {**row.readings, **found['readings']}.items() if value is not None}
        values = {
            'readings': dict(sorted(readings.items())[-_KEEP:]),
            'source': found['source'], 'partial': found['partial'], 'read_at': int(time()), 'problem': None,
        }
    except Exception as error:
        # The error can hold what a sheet or V3 answered. Log only what kind it was.
        problem = error.problem if isinstance(error, NumberError) else 'source'
        log.warning('Wilo could not read a number: %s, %s', problem, type(error).__name__)
        values = {'problem': problem, 'next_read_at': int(time()) + RETRY_SECONDS}
    async with get_async_db() as db:
        await db.execute(update(WiloNumber).where(WiloNumber.id == row.id).values(**values))
        await db.commit()


async def answer_proposal(user_id: str, number_id: str, answer: Literal['confirmed', 'rejected']) -> bool:
    """A leader of the company decides about a proposal, or its author takes it back. False when it is not theirs to do."""
    from open_webui.models.notifications import emit_changes, insert_notifications

    today = datetime.now(WIB).date()
    async with get_async_db() as db:
        company = await load_company(db)
    if not company:
        return False
    async with _changing(company.top) as db:
        company = await load_company(db)
        row = next((row for row in company.numbers if row.id == number_id and not row.confirmed_by), None) if company else None
        if not row or not company.leads(user_id, row.team_id) and (answer == 'confirmed' or row.set_by != user_id):
            return False
        who = (await names_of(db, [user_id])).get(user_id, 'Pimpinan')
        still = (WiloNumber.id == row.id, WiloNumber.confirmed_by.is_(None))  # Two leaders can decide at the same moment.
        if answer == 'confirmed':
            versions = _versions(company, row.team_id, row.name, today)
            starts_on = _starts(versions, today)
            if (row.ends_on or '9999') < starts_on.isoformat():
                raise BlockerChanged('Target ini akan berakhir sebelum bisa mulai. Tolak, lalu minta usulan baru.')
            if not _may_set(company, row.set_by, row.team_id):
                raise BlockerChanged('Pengusulnya tidak lagi memimpin divisi, jadi angkanya tidak bisa dibaca. Tolak, lalu minta usulan baru.')
            changed = await db.execute(update(WiloNumber).where(*still).values(
                confirmed_by=user_id, confirmed_at=int(time()), starts_on=starts_on.isoformat(),
            ))
            await _end(db, versions, starts_on - DAY)
            message = f'{who} menetapkan target perusahaan “{row.name}”. Angkanya ada di Aktivitas Wilo.'
            readers = {*company.heads(), row.set_by}
        else:
            changed = await db.execute(delete(WiloNumber).where(*still))
            message, readers = f'{who} menolak usulan target perusahaan “{row.name}”.', {row.set_by}
        if not changed.rowcount:
            return False
        told = await insert_notifications(
            recipients={id: 'system.announcement' for id in readers - {user_id}},
            event_key=f'wilo.number:{row.id}:{answer}', data={'message': message}, db=db,
        )
        await db.commit()
    await emit_changes(told)
    return True


async def leads_a_team(user_id: str) -> bool:
    async with get_async_db() as db:
        company = await load_company(db)
    return bool(company) and 'owner' in company.roles.get(user_id, {}).values()


async def manage_number_target(
    method: Literal['set', 'link', 'stop'],
    name: str = '',
    team: str = '',
    goal: float | None = None,
    better: Literal['higher', 'lower'] | None = None,
    period: Literal['week', 'month'] = 'month',
    dataset: str = '',
    measure: str = '',
    filters: list[dict] | None = None,
    date_basis: str = '',
    sheet: str = '',
    cell: str = '',
    decimals: Literal['comma', 'point'] | None = None,
    unit: str = '',
    ends_on: str = '',
    helps: str = '',
    __request__=None,
    __user__: dict = None,
    __event_call__: callable = None,
) -> str:
    """
    Set a target for a number that V3 or a Google Sheet already holds, such as unpaid invoices or gross profit. For how
    fast requests are closed use manage_target, which also shows every target.
    The leader sees a card with the number as it is now, and nothing changes until they tap Simpan there. So do not ask
    for confirmation yourself.
    set: ask for what is missing: which number, the goal, and whether higher or lower is better. Never choose the goal
    yourself. For V3, find dataset, measure and filters with query_metadata first. For a sheet, ask for its link and the
    cell. The sheet does the calculation, and Wilo reads the result.
    link: say which company target a team's target helps. Leave name empty for the team's on-time target.
    stop: end a number target today.
    For a target of the whole company, give the company's name as team. From a leader of the company it counts right
    away. From the head of a division it is a proposal, which a leader of the company approves later in Aktivitas. The
    card says which. When a company target gets no help from this person's division yet, suggest one target that would
    really move it, and ask what they think.

    :param method: set, link or stop
    :param name: A short name for the target, such as Invoice lewat 90 hari. No amounts
    :param team: The team's name, or the company's. Empty means the one team this person leads
    :param goal: For set. The number to reach, such as 1000000000 or 32.5
    :param better: For set. higher when the goal is a minimum, lower when it is a maximum
    :param period: For set. week or month
    :param dataset: For V3. The data set from query_metadata
    :param measure: For V3. One measure of that data set
    :param filters: For V3, optional. Such as [{"field": "aging_bucket", "values": ["overdue_91_plus"]}]
    :param date_basis: For V3, optional. Another date basis from query_metadata, or current_receivables
    :param sheet: For a sheet. The full link
    :param cell: For a sheet, with the name of its tab. One cell such as Ringkasan!B4, or one column such as Data!C2:C,
        whose last filled cell counts
    :param decimals: For a sheet, only after they said how to read a number such as 1.250. comma or point
    :param unit: For a sheet, optional. A short unit such as unit, kg or hari
    :param ends_on: For set, optional. The last day as YYYY-MM-DD, for a goal with an end
    :param helps: For set or link. The name of the company target it helps. Empty with link removes the link
    :return: JSON with what happened, or what to ask
    """
    try:
        given = {
            'dataset': dataset, 'measure': measure, 'filters': filters, 'date_basis': date_basis, 'sheet': sheet,
            'cell': cell, 'decimals': decimals,
        }
        result = await _manage_number(
            method, name, team, goal, better, period, given, unit, ends_on, helps, __request__, __user__['id'], __event_call__
        )
    except BlockerError as error:
        result = {'saved': False, 'error': str(error)}
    except Exception as error:
        log.warning('Wilo number tool failed: %s', type(error).__name__)
        result = {'error': 'Something went wrong. Nothing was changed.'}
    return JSONCodec.dumps(result, ensure_ascii=False)


_ASK = {
    'sign_in': '{app} has to be connected in this chat first. Without a button for it, an admin has to add it.',
    'access': 'V3 does not let this person read that number.',
    'names': 'V3 does not know this combination. Look up the names and values with query_metadata, then try again.',
    'source': '{app} could not be read now. Check that this person can open it, and try again later.',
    'cell': 'That range has more than one column. Ask for one cell or one column.',
    'number': 'There is no exact number there. Ask which cell holds it, written out and not as 1,2 M or 12 juta.',
    'ambiguous': 'The sheet shows a number such as 1.250 or 1,250. Ask whether the sign separates thousands or decimals, '
                 'then use set again with decimals.',
}


def _source(given: dict) -> dict | str:
    """The checked place of a number, or what to ask."""
    if bool(given['dataset']) == bool(given['sheet']):
        return 'Give either a V3 dataset and measure, or a sheet link and cell.'
    if given['sheet']:
        link, cell = _SHEET.fullmatch(given['sheet'].strip()), given['cell'].strip()
        if not link or not _CELL.fullmatch(cell):
            return ('Ask for the full Google Sheets link, and for one cell with the name of its tab such as Ringkasan!B4, '
                    'or one column such as Data!C2:C.')
        return {'sheet': link[1], 'cell': cell, 'comma': {'comma': True, 'point': False}.get(given['decimals'])}
    filters = given['filters'] or []
    if not given['measure'].strip() or not all(
        isinstance(part, dict) and isinstance(part.get('field'), str) and isinstance(part.get('values'), list)
        and part['values'] and all(isinstance(value, str) for value in part['values'])
        for part in filters
    ):
        return 'Use a measure and filters from query_metadata. Each filter has a field and a list of texts as values.'
    source = {'dataset': given['dataset'].strip(), 'measure': given['measure'].strip()}
    if filters:
        source['filters'] = [{'field': part['field'], 'values': part['values']} for part in filters]
    if given['date_basis'].strip():
        source['date_basis'] = given['date_basis'].strip()
    return source


async def _manage_number(method, name, team, goal, better, period, given, unit, ends_on, helps, request, user_id, ask):
    today = datetime.now(WIB).date()
    async with get_async_db() as db:
        company = await load_company(db)
    # The head of a division who names the whole company means a proposal. Only its leaders decide about it.
    proposes = (
        bool(company) and team.strip().casefold() == company.teams[company.top].name.casefold()
        and user_id in company.heads() and not company.leads(user_id, company.top)
    )
    team_id, problem = (company.top, None) if proposes else pick_team(company, user_id, team)
    if problem:
        return {'error': problem}
    if method not in ('set', 'link', 'stop') or proposes and method != 'set':
        return {'error': 'Only a leader of the company can change a company target.' if proposes else 'Use set, link or stop.'}
    if ask is None:
        return {'error': 'Changing a target needs the chat to be open in a browser.'}
    helped = _versions(company, company.top, helps, today)[-1:] if helps.strip() else []
    if helps.strip() and (team_id == company.top or not helped):
        return {'error': f'Ask which company target it helps. There are: {_names(company, company.top, today)}.'}
    helps = helped[0].name if helped else None
    versions = _versions(company, team_id, name, today) if name.strip() else []
    if method == 'set':
        return await _set(
            company, team_id, versions, name, goal, better, period, given, unit, ends_on, helps, request, user_id, ask, today
        )

    team_name = company.teams[team_id].name
    if name.strip() and not versions or method == 'stop' and not versions:
        return {'error': f'Ask which number target. This team has: {_names(company, team_id, today)}.'}
    own = company.own(team_id, today) or company.own(team_id, company.starts(team_id, today))
    if method == 'link' and not versions and not own:
        return {'error': 'This team has no on-time target of its own. Set one first, or name a number target.'}
    what = f'Target “{versions[-1].name}”' if versions else 'Target tepat waktu'
    question = (
        f'{what} tim {team_name} berhenti hari ini.' if method == 'stop'
        else f'{what} tim {team_name} membantu target perusahaan “{helps}”. Semua kepala divisi melihat angkanya.' if helps
        else f'{what} tim {team_name} tidak lagi membantu target perusahaan.'
    )
    card = confirm_card(
        f'Target tim {team_name}', question, ('Simpan', 'Langsung berlaku.'), ('Jangan', 'Tidak ada yang berubah.')
    )
    if await tapped(ask, card) != 'Simpan':
        return {'saved': False, 'reason': 'The leader did not tap Simpan. Nothing changed, and the card is closed.'}
    async with _changing(team_id) as db:
        latest = await load_company(db)
        if not latest or not latest.leads(user_id, team_id) or (
            versions and _state(_versions(latest, team_id, name, today)) != _state(versions)
        ):
            return {'saved': False, 'reason': _CHANGED}
        if method == 'stop':
            await _end(db, versions, today)
        elif versions:
            await db.execute(update(WiloNumber).where(WiloNumber.id.in_([row.id for row in versions])).values(helps=helps))
        else:
            await db.execute(
                update(WiloTarget)
                .where(WiloTarget.team_id == team_id, WiloTarget.starts_on >= own.starts_on, WiloTarget.goal.is_not(None))
                .values(helps=helps)
            )
        await db.commit()
    return {'saved': True}


async def _set(
    company, team_id, versions, name, goal, better, period, given, unit, ends_on, helps, request, user_id, ask, today
) -> dict:
    from open_webui.utils.models import get_available_wilo_model

    name = shareable(name, 'Tulis dulu nama targetnya.')
    try:
        goal = Decimal(str(goal))
    except InvalidOperation:
        goal = Decimal('NaN')
    if len(name) > 60:
        return {'error': 'Use a shorter name, at most 60 characters.'}
    if not goal.is_finite() or abs(goal) >= 10**15 or better not in ('higher', 'lower') or period not in ('week', 'month'):
        return {'error': 'Ask for the number to reach, whether higher or lower is better, and week or month.'}
    if isinstance(source := _source(given), str):
        return {'error': source}
    proposes = not company.leads(user_id, team_id)
    starts_on = _starts(versions, today)
    # A change keeps the link that the leader made before.
    helps = helps or (company.helped(versions[-1].helps) if versions else None)
    try:
        ends_on = date.fromisoformat(ends_on).isoformat() if ends_on else None
    except ValueError:
        ends_on = ''
    if ends_on is not None and ends_on < starts_on.isoformat():
        return {'error': f'Ask for the last day as YYYY-MM-DD, on {starts_on.isoformat()} or later.'}
    async with get_async_db() as db:
        approvers = await names_of(db, company.owners(company.top))
    if proposes and not approvers:
        return {'error': 'Nobody leads the company in Teams yet, so nobody could approve it. An admin has to add a leader.'}

    user = await Users.get_user_by_id(user_id)
    try:
        found = await _read_number(
            request, user, await get_available_wilo_model(request, user), source, period, today, before=True
        )
    except NumberError as error:
        return {'saved': False, 'error': _ASK[error.problem].format(app='Google Sheets' if 'sheet' in source else 'ERP')}
    if not (readings := {start: value for start, value in found['readings'].items() if value is not None}):
        return {'saved': False, 'error': _ASK['names']}  # V3 averages nothing at all here.
    now = int(time())
    row = WiloNumber(
        id=str(uuid4()), team_id=team_id, name=name, source=found['source'], at_least=better == 'higher', goal=str(goal),
        unit=found['unit'] or re.sub(r'[^\w³²/ ]', '', unit).strip()[:12], period=period, helps=helps,
        starts_on=(today if proposes else starts_on).isoformat(), ends_on=ends_on, set_by=user_id, set_at=now,
        confirmed_by=None if proposes else user_id, confirmed_at=None if proposes else now, readings=readings,
        partial=found['partial'], read_at=now, next_read_at=now + READ_SECONDS,
    )
    if await tapped(ask, _card(company, row, versions, sorted(approvers.values()), today)) != 'Simpan':
        return {'saved': False, 'reason': 'They did not tap Simpan. Nothing changed, and the card is closed.'}
    if not await _save(row, versions, today):
        return {'saved': False, 'reason': _CHANGED}
    return {'saved': True, 'waits_for_approval': proposes, 'starts_on': row.starts_on}


def _card(company: Company, row: WiloNumber, versions: list[WiloNumber], approvers: list[str], today: date) -> dict:
    """What the leader confirms: the number that was just read, with its goal, its source and who will see it."""
    team, whole = company.teams[row.team_id].name, row.team_id == company.top
    value, earlier, first, before = _around(row, today)
    parts = (
        f'{row.name}: {_goal(row)}, dihitung per {"bulan" if row.period == "month" else "minggu"}.',
        (f'Angkanya {shown(value, row.unit)} {_when(row, first, True)}' if value
         else f'Belum ada angkanya {_when(row, first, True).removeprefix("sejauh ini ")}')
        + (f', dan {shown(earlier, row.unit)} {_when(row, before, False)}.' if earlier else '.'),
        f'Sumbernya {_origin(row)[0]}, dibaca dengan akses kamu.',
        row.partial and 'V3 hanya menghitung pelanggan yang ditugaskan ke kamu.',
        versions and row.confirmed_by and
        f'Sekarang targetnya {_goal(versions[0])}. Yang baru mulai {day_text(date.fromisoformat(row.starts_on), today)}.',
        row.ends_on and f'Berakhir {day_text(date.fromisoformat(row.ends_on), today)}.',
        row.helps and f'Membantu target perusahaan “{row.helps}”.',
        'Semua kepala divisi melihat angkanya.' if whole else
        f'Semua orang di tim {team}{", pimpinan di atasnya dan semua kepala divisi" if row.helps else " dan pimpinan di atasnya"} '
        'melihat angkanya.',
    )
    return confirm_card(
        f'Target {"perusahaan" if whole else f"tim {team}"}', ' '.join(filter(None, parts)),
        ('Simpan', 'Wilo memberi tahu mereka.' if row.confirmed_by
         else f'Jadi usulan, dan berlaku setelah disetujui {" atau ".join(approvers)}.'),
        ('Jangan', 'Tidak ada yang berubah.'),
    )


async def _save(row: WiloNumber, versions: list[WiloNumber], today: date) -> bool:
    """Save what was just confirmed. False when they lost the team meanwhile, or someone else changed this target."""
    from open_webui.models.notifications import emit_changes, insert_notifications

    async with _changing(row.team_id) as db:
        company = await load_company(db)
        rights = company and (company.leads if row.confirmed_by else lambda *who: _may_set(company, *who))
        if not company or not rights(row.set_by, row.team_id):
            return False
        latest = _versions(company, row.team_id, row.name, today)
        if _state(latest) != _state(versions):
            return False
        who, whole = (await names_of(db, [row.set_by])).get(row.set_by, 'Pimpinan'), row.team_id == company.top
        if row.confirmed_by:
            await _end(db, latest, date.fromisoformat(row.starts_on) - DAY)
            readers = company.heads() if whole else [id for id in company.roles if _inside(company, id, row.team_id)]
            team = 'perusahaan' if whole else f'tim {company.teams[row.team_id].name}'
            message = f'{who} menetapkan target {team} “{row.name}”. Angkanya ada di Aktivitas Wilo.'
        else:
            # A corrected proposal takes the place of the one before.
            await db.execute(delete(WiloNumber).where(WiloNumber.id.in_([
                old.id for old in company.numbers
                if old.set_by == row.set_by and not old.confirmed_by and old.name.casefold() == row.name.casefold()
            ])))
            readers = company.owners(company.top)
            message = f'{who} mengusulkan target perusahaan “{row.name}”. Setujui atau tolak di Aktivitas Wilo.'
        # Without the numbers: a message stays in the inbox after someone leaves the team.
        told = await insert_notifications(
            recipients={id: 'system.announcement' for id in readers if id != row.set_by},
            event_key=f'wilo.number:{row.id}', data={'message': message}, db=db,
        )
        db.add(row)
        await db.commit()
    await emit_changes(told)
    if not row.confirmed_by:
        await asyncio.gather(*(
            send_native_push(reader, f'wilo.number:{row.id}', route='team', target={'kind': 'number', 'id': row.id})
            for reader in told
        ))
    return True
