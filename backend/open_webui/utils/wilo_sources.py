"""More work, such as overdue invoices in ERP. Each source is switched on by itself, after people tested it."""

import asyncio
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select, update

from open_webui.env import V3_URL
from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat, Chats, _wilo_chat_id, is_owner_wilo_chat
from open_webui.models.config import Config
from open_webui.models.users import User
from open_webui.models.wilo import WiloEmployee, WiloItem
from open_webui.utils.misc import sanitize_data_for_db
from open_webui.utils.wilo import WIB, literal_text
from open_webui.utils.wilo_targets import DAY, day_text
from open_webui.utils.wilo_waiting import WAITING, waiting_customers

log = logging.getLogger(__name__)

SOURCES_KEY = 'wilo.sources'
Mode = Literal['off', 'shadow', 'on']
Verdict = Literal['right', 'wrong']
# Saved titles are hidden this long after the last check that had them. From Saturday 18.00 to Monday 07.00 there is none.
SHOWN_SECONDS = 2 * 86400
_ROWS = 20  # In Aktivitas, and always enough for a test.
_BRIEF_LINES = 5
_NAMED = 2  # How many items a line in the brief names.
_REASONS = 5
_STATS = 30 * DAY
_MATCH_SECONDS = 4  # For whose customers the chats are, after at most 15 for everything else.


@dataclass(frozen=True)
class Source:
    title: str
    page: str  # The page in V3, by record ID.
    when: Literal['daily', 'monday', 'urgent'] = 'daily'
    named_by: Literal['label', 'customer', 'both'] = 'both'
    hint: str = ''  # What the person should know before they do something.
    most: int = _ROWS
    a_day: int | None = None  # New ones in one brief. The rest waits for the next days.


SOURCES = {
    WAITING: Source('Customer menunggu balasan WhatsApp', 'customer/{}/show', 'urgent', 'customer'),
    'container_delayed': Source(
        'Kontainer terlambat', 'container/{}', 'urgent', 'label', 'Customernya sudah dapat broadcast dari V3.'
    ),
    'invoice_overdue': Source('Invoice lewat jatuh tempo', 'invoice/{}/show'),
    'invoice_due': Source('Invoice segera jatuh tempo', 'invoice/{}/show'),
    'deal_late': Source('Deal lewat tanggal perkiraan', 'lead/{}/show', named_by='label'),
    'lead_idle': Source('Lead belum ditindaklanjuti', 'lead/{}/show', named_by='label', most=5, a_day=5),
    'container_arrived': Source('Kontainer tiba di Jakarta', 'container/{}', named_by='label'),
    'quiet_customer': Source('Customer sudah lama tidak kirim', 'customer/{}/show', 'monday', 'customer'),
    'finance_cleanup': Source('Invoice perlu dibereskan', 'invoice/{}/show', 'monday'),
    'no_owner': Source('Customer tanpa sales aktif', 'customer/{}/show', named_by='customer'),
}


class _Item(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    record_id: str = Field(pattern=r'^\d{1,19}$')
    label: str
    customer_id: str
    customer: str
    state: str
    date: str
    count: int
    owing: int

    @field_validator('date')
    @classmethod
    def _readable(cls, value: str) -> str:
        """Empty for a day that does not exist, such as MySQL's 0000-00-00. One bad date must not hide everything else."""
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            return ''


class _Answer(BaseModel):
    source: str
    status: Literal['ok', 'not_permitted', 'failed']
    truncated: bool
    items: list[_Item]
    kept: list[str] = []  # Items whose key begins with one of these could not be checked now.


class WorkItems(BaseModel):
    """What ERP's `work_items` says about this employee's own work."""

    employee_id: str = Field(pattern=r'^\d{1,19}$')
    sources: list[_Answer]


async def source_modes(user_id: str) -> dict[str, Mode]:
    """The sources this person gets: those that are on, and those they test."""
    saved = await Config.get(SOURCES_KEY) or {}
    modes = {}
    for name in SOURCES:
        setting = saved.get(name) or {}
        if setting.get('mode') == 'on' or setting.get('mode') == 'shadow' and user_id in setting.get('testers', ()):
            modes[name] = setting['mode']
    return modes


async def read_sources(client, specs: list[dict], user_id: str) -> WorkItems | None:
    """Ask ERP for the sources this person gets. None when there is nothing to ask, or ERP has no such tool yet."""
    tools, modes, answer = {spec['name']: spec for spec in specs}, await source_modes(user_id), None
    # An older ERP refuses the whole question when it does not know one of them.
    known = tools['work_items']['parameters']['properties']['sources']['items']['enum'] if 'work_items' in tools else ()
    if wanted := [name for name in modes if name in known and name != WAITING]:
        result = await client.call_tool_raw('work_items', {'sources': wanted})
        if result.get('isError'):
            raise ValueError('ERP could not list the work items')
        # Names of leads come from a public form, and Postgres refuses some characters that MySQL keeps.
        answer = WorkItems.model_validate(sanitize_data_for_db(result.get('structuredContent')))
        if not {part.source for part in answer.sources} <= set(wanted):
            raise ValueError('ERP answered about another source')
    if WAITING in modes and 'customer_match' in tools:
        connections = (await Config.get(SOURCES_KEY))[WAITING].get('connections') or []
        try:
            async with asyncio.timeout(_MATCH_SECONDS):
                employee_id, waiting = await waiting_customers(client, connections, datetime.now(WIB))
            answer = answer or WorkItems(employee_id=employee_id, sources=[])
            answer.sources.append(_Answer.model_validate(waiting))
        except Exception as error:
            if not answer:
                raise
            # The other sources are fine, so keep those. The next check asks again.
            log.warning('Wilo could not match the WhatsApp chats: %s', type(error).__name__)
    elif WAITING in modes and answer:
        answer.sources.append(_Answer(source=WAITING, status='not_permitted', truncated=False, items=[]))
    return answer


async def save_sources(user_id: str, answer: WorkItems, now: int) -> None:
    """Replace each readable source and record checks even when no work was returned."""
    async with Chats._chat_transaction(_wilo_chat_id(user_id)) as (db, chat):
        employee = await db.get(WiloEmployee, user_id)
        if not is_owner_wilo_chat(chat, user_id) or not employee or employee.erp_employee_id != answer.employee_id:
            return  # The account is gone, or this V3 login belongs to someone else.
        activity = chat.meta.get('wilo_activity', {})
        previous = activity.get('source_checks', {})
        checks = dict(previous.get('checks', {})) if previous.get('employee_id') == answer.employee_id else {}
        for part in answer.sources:
            if part.status != 'ok':
                prior_check = checks.get(part.source, {}).get('checked_at')
                checks[part.source] = {
                    'at': now,
                    'status': 'unavailable' if part.status == 'failed' else 'off',
                    'checked_at': prior_check if part.status == 'failed' else None,
                }
                if part.status == 'failed':
                    log.warning('Wilo: %s could not be read', part.source)
                    continue
                await db.execute(
                    update(WiloItem)
                    .where(WiloItem.user_id == user_id, WiloItem.source_key.startswith(f'{part.source}:'), WiloItem.status == 'open')
                    .values(status='removed', done_at=None)
                )
                continue
            checks[part.source] = {
                'at': now, 'checked_at': now, 'status': 'partial' if part.truncated or part.kept else 'ready',
            }
            saved = {item.source_key: item for item in await db.scalars(
                select(WiloItem).where(WiloItem.user_id == user_id, WiloItem.source_key.startswith(f'{part.source}:'))
            )}
            seen, records = set(), {row.record_id for row in part.items}
            kept = tuple(f'{part.source}:{key}' for key in part.kept)
            for rank, row in enumerate(part.items):
                key = f'{part.source}:{row.key}'
                seen.add(key)
                if key not in saved:
                    saved[key] = WiloItem(
                        id=str(uuid4()), user_id=user_id, source_key=key, started_at=now, first_seen_at=now
                    )
                    db.add(saved[key])
                item = saved[key]
                item.title = _title(SOURCES[part.source], row)
                item.data = {**row.model_dump(exclude={'key'}), 'rank': rank}
                if item.status == 'done':
                    item.told_at = None  # It was solved, and now it is back.
                item.status, item.done_at, item.last_seen_at = 'open', None, now
            for key, item in saved.items():
                # Of a list that was cut off, nobody knows what happened to the rest, unless it is there in another state.
                gone = not part.truncated or item.data['record_id'] in records
                if key not in seen and not key.startswith(kept) and item.status == 'open' and gone:
                    item.status, item.done_at = 'done', now
        chat.meta = {**chat.meta, 'wilo_activity': {
            **activity, 'source_checks': {'employee_id': answer.employee_id, 'checks': checks},
        }}


def _title(source: Source, row: _Item) -> str:
    names = {'label': (row.label,), 'customer': (row.customer,), 'both': (row.label, row.customer)}[source.named_by]
    title = ' '.join(' '.join(filter(None, names)).split()) or row.record_id
    return title if any(map(str.isalpha, title)) else f'Nomor {title}'  # The chat reads [102] as a citation, not as a link.


def _note(name: str, data: dict, today: date) -> str:
    """What is going on with this one."""
    day = day_text(date.fromisoformat(data['date']), today) if data['date'] else 'tidak diketahui'
    customers = f'{data["count"]} customer kamu'
    match name:
        case 'invoice_overdue':
            return f'lewat {data["state"].replace("91+", "lebih dari 90")} hari, jatuh tempo {day}'
        case 'invoice_due':
            return f'jatuh tempo {day}'
        case 'finance_cleanup':
            return {
                'no_due_date': 'belum ada tanggal jatuh tempo', 'part_paid': f'baru dibayar sebagian, jatuh tempo {day}',
            }.get(data['state'], f'lewat lebih dari 90 hari, jatuh tempo {day}')
        case 'deal_late':
            return f'perkiraan transaksinya {day}'
        case 'lead_idle':
            return f'terakhir {day}'
        case 'container_delayed':
            return f'{data["state"]}, {customers}' if data['state'] else customers
        case 'container_arrived':
            owing = f', {data["owing"]} masih punya tagihan' if data['owing'] else ''
            return f'tiba {day}, {customers}{owing}'
        case 'quiet_customer':
            return f'kiriman terakhir {day}'
        case 'no_owner':
            overdue = f', {data["count"]} invoice lewat jatuh tempo' if data['count'] else ''
            return f'transaksi terakhir {day}{overdue}'
        case 'wa_waiting':
            group = f' di grup {data["label"]}' if data['label'] else ''
            return f'menunggu sejak {day} pukul {datetime.fromisoformat(data["state"]):%H.%M}{group}'


def _open(items, modes: dict[str, Mode], now: int) -> dict[str, list[WiloItem]]:
    """What still waits, by source and in ERP's order. first_seen_at in the future means: not now."""
    found = defaultdict(list)
    for item in items:
        name = item.source_key.partition(':')[0]
        if (
            name in modes and item.status == 'open' and item.verdict != 'wrong'
            and item.first_seen_at <= now and item.last_seen_at > now - SHOWN_SECONDS
        ):
            found[name].append(item)
    return {name: sorted(found[name], key=lambda item: item.data['rank']) for name in SOURCES if name in found}


def _link(name: str, item: WiloItem) -> str:
    return f'{V3_URL}/{SOURCES[name].page.format(item.data["record_id"])}'


def sources_view(items, modes: dict[str, Mode], now: datetime) -> list[dict]:
    """The lists in Aktivitas. What the last brief counted comes first, because it named only a few of those."""
    return [
        {
            'source': name,
            'title': SOURCES[name].title,
            'testing': modes[name] == 'shadow',
            'count': len(rows),
            'rows': [
                {
                    'id': item.id, 'title': item.title, 'note': _note(name, item.data, now.date()),
                    'url': _link(name, item), 'verdict': item.verdict, 'checked_at': item.last_seen_at,
                    **({'due': item.data['date']} if name in ('invoice_due', 'invoice_overdue', 'deal_late') else {}),
                    **({'affected': item.data['count']} if name in ('container_arrived', 'container_delayed') else {}),
                }
                for item in sorted(rows, key=lambda item: -(item.told_at or 0))[
                    : _ROWS if modes[name] == 'shadow' else SOURCES[name].most
                ]
            ],
        }
        for name, rows in _open(items, modes, int(now.timestamp())).items()
    ]


def _untold(items, modes: dict[str, Mode], now: datetime, when: tuple) -> dict[str, list[WiloItem]]:
    """What Wilo did not mention yet, in the order of when. Never what is still being tested."""
    live = {name: mode for name, mode in modes.items() if mode == 'on' and SOURCES[name].when in when}
    found = {
        name: [item for item in rows if item.told_at is None][: SOURCES[name].a_day]
        for name, rows in _open(items, live, int(now.timestamp())).items()
    }
    return {name: found[name] for name in sorted(found, key=lambda name: when.index(SOURCES[name].when)) if found[name]}


def _lines(found: dict[str, list[WiloItem]], now: datetime) -> list[str]:
    lines = []
    for name, rows in found.items():
        named = [f'[{literal_text(item.title)}]({_link(name, item)}) {literal_text(_note(name, item.data, now.date()))}'
                 for item in rows[:_NAMED]]
        rest = [f'{len(rows) - _NAMED} lainnya'] if len(rows) > _NAMED else []
        hint = f'. {SOURCES[name].hint}' if SOURCES[name].hint else ''
        lines.append(f'- {SOURCES[name].title} ({len(rows)}): {"; ".join(named + rest)}{hint}')
    return lines


async def brief_sources(user_id: str, now: datetime, activity: dict) -> str | None:
    """What Wilo did not mention yet. Remembers in activity which items that are, until the message is posted."""
    if not (modes := await source_modes(user_id)):
        return None
    async with get_async_db() as db:
        items = list(await db.scalars(
            select(WiloItem).where(WiloItem.user_id == user_id, WiloItem.status == 'open', WiloItem.told_at.is_(None))
        ))
    # What comes only on Monday goes before what can wait for Tuesday.
    found = _untold(items, modes, now, ('urgent', 'monday', 'daily') if now.weekday() == 0 else ('urgent', 'daily'))
    shown = dict(list(found.items())[:_BRIEF_LINES])
    if not shown:
        return None
    activity['telling'] = [item.id for rows in shown.values() for item in rows]
    more = '\n- Yang lain ada di Aktivitas' if len(found) > len(shown) else ''
    return 'Yang baru untuk kamu:\n\n' + '\n'.join(_lines(shown, now)) + more


async def urgent_sources(user_id: str | None = None) -> dict[str, Mode]:
    """The urgent sources that someone gets, or without a person the setting of each."""
    if user_id:
        modes = await source_modes(user_id)
    else:
        modes = {name: setting.get('mode') for name, setting in (await Config.get(SOURCES_KEY) or {}).items()}
    return {name: mode for name, mode in modes.items() if name in SOURCES and SOURCES[name].when == 'urgent'}


def urgent_items(names: list[str], now: int) -> tuple:
    """What came in and still waits, says a check of this hour. After a day it is no news, and the brief has it."""
    return (
        WiloItem.status == 'open', WiloItem.told_at.is_(None), WiloItem.verdict.is_distinct_from('wrong'),
        WiloItem.last_seen_at > now - 3600, WiloItem.first_seen_at.between(now - 86400, now),
        or_(*(WiloItem.source_key.startswith(f'{name}:') for name in names)),
    )


async def urgent_lines(db, user_id: str, modes: dict[str, Mode], now: datetime, activity: dict) -> str | None:
    names = [name for name in modes if SOURCES[name].when == 'urgent']
    # Locked in the order in which a check saves them, so the two never wait for each other.
    items = list(await db.scalars(
        select(WiloItem).where(WiloItem.user_id == user_id, *urgent_items(names, int(now.timestamp())))
        .order_by(WiloItem.id).with_for_update()
    )) if names else []
    if not (found := _untold(items, modes, now, ('urgent',))):
        return None
    activity['telling'] = [item.id for rows in found.values() for item in rows]
    return 'Ini baru masuk dan perlu kamu lihat sekarang:\n\n' + '\n'.join(_lines(found, now))


async def mark_told(db, user_id: str, activity: dict) -> None:
    """Part of the transaction that posts the message, so an item is never lost or mentioned twice."""
    if ids := activity.pop('telling', None):
        await db.execute(
            update(WiloItem).where(WiloItem.user_id == user_id, WiloItem.id.in_(ids)).values(told_at=int(time()))
        )


async def judge_item(user_id: str, item_id: str, verdict: Verdict, why: str | None) -> bool:
    """Say whether an item is really work for this person. False when it is not theirs to say, or already gone."""
    modes = await source_modes(user_id)
    async with get_async_db() as db:
        item = await db.get(WiloItem, item_id)
        name = item.source_key.partition(':')[0] if item else None
        # Right matters only while a source is tested. Wrong matters always.
        if not item or item.user_id != user_id or name not in modes or verdict == 'right' and modes[name] != 'shadow':
            return False
        judged = await db.execute(
            update(WiloItem)
            .where(WiloItem.id == item_id, WiloItem.status == 'open', or_(WiloItem.verdict.is_(None), WiloItem.verdict != 'wrong'))
            .values(verdict=verdict, verdict_why=why, verdict_at=int(time()))
        )
        await db.commit()
    return bool(judged.rowcount)


async def sources_report() -> list[dict]:
    """For the admin, next to each switch: what people said in the last 30 days about what Wilo told or showed them."""
    saved = await Config.get(SOURCES_KEY) or {}
    since = int((datetime.now(WIB) - _STATS).timestamp())
    seen, verdicts, reasons = Counter(), Counter(), defaultdict(list)
    async with get_async_db() as db:
        rows = await db.execute(
            select(WiloItem.source_key, WiloItem.verdict, WiloItem.verdict_why)
            .where(
                WiloItem.last_seen_at >= since, WiloItem.source_key.not_like('v3\\_%', escape='\\'),
                or_(WiloItem.told_at.is_not(None), WiloItem.verdict.is_not(None)),
            )
            .order_by(WiloItem.verdict_at.desc())
        )
        for key, verdict, why in rows:
            name = key.partition(':')[0]
            seen[name] += 1
            verdicts[name, verdict] += 1
            if why and len(reasons[name]) < _REASONS:
                reasons[name].append(why)
    return [
        {
            'source': name, 'title': source.title, 'mode': (saved.get(name) or {}).get('mode', 'off'),
            'testers': (saved.get(name) or {}).get('testers', []),
            'connections': (saved.get(name) or {}).get('connections', []), 'seen': seen[name],
            'right': verdicts[name, 'right'], 'wrong': verdicts[name, 'wrong'], 'reasons': reasons[name],
        }
        for name, source in SOURCES.items()
    ]


async def wilo_people() -> list[dict]:
    """Everyone who started Wilo, for choosing who tests a source."""
    async with get_async_db() as db:
        rows = await db.execute(
            select(User.id, User.name).join(Chat, Chat.user_id == User.id)
            .where(Chat.wilo_next_brief_at.is_not(None)).order_by(User.name)
        )
        return [{'id': id, 'name': name} for id, name in rows]
