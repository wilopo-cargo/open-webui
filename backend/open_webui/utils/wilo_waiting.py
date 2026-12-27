"""Customers who wait for an answer on WhatsApp, read through the connections an admin chose. Never calls a model.

Zernio has the one-to-one chats. WhatsApp Internal has the customers' groups, with the customer's marking in the name.
ERP then tells each employee which of these customers are theirs. No message text is saved, and nothing is ever sent.
"""

import asyncio
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import UTC, date, datetime
from datetime import time as clock
from time import monotonic, time
from typing import Literal, NamedTuple
from urllib.parse import quote, urlsplit

import aiohttp
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from open_webui.internal.db import get_async_db
from open_webui.models.config import Config
from open_webui.models.wilo import WiloChannel
from open_webui.utils.headers import bearer_auth_header
from open_webui.utils.misc import sanitize_data_for_db
from open_webui.utils.session_pool import get_session
from open_webui.utils.wilo import WIB
from open_webui.utils.wilo_targets import DAY, HOLIDAYS_KEY

log = logging.getLogger(__name__)

WAITING = 'wa_waiting'  # Its name among the sources.
READ_SECONDS = 10 * 60
FRESH_SECONDS = 3600
KEEP_SECONDS = 14 * 86400
_ROUND_SECONDS = 9 * 60  # Another worker may start the next round after ten minutes.
_FIRST_SECONDS = 3 * 86400  # How far back Zernio is read the first time. Each chat costs a request.
_WAIT_SECONDS = 2 * 3600  # Of working time.
_GREETING_SECONDS = 10
_FAILURES = 3  # Chats in a row that Zernio cannot give. Then it is Zernio, and not the chat.
_MATCH = 100  # What ERP accepts in one question,
_NAME = 200  # and the longest name in it.
_UNMARKED = 20
# The MCP server of Zernio's first version cannot list only what changed. This takes the same key.
ZERNIO_API = 'https://api.zernio.com/v2'
ZERNIO_SPACING = 2  # Seconds between two requests. Zernio allows 60 a minute for everything that uses the workspace.
_ZERNIO_TIMEOUT = aiohttp.ClientTimeout(total=10)
# 88/WC-CONTOH or 88/WC-CONTOH/HK. ERP knows the real ones. This only finds the groups that have one, and which are of one customer.
_MARKING = re.compile(r'\d+/([A-Za-z0-9]+(?:[-/.][A-Za-z0-9]+)*)')
_CLOSING = {'ok', 'oke', 'okay', 'okey', 'sip', 'siap', 'baik', 'noted', 'makasih', 'mksh', 'trims', 'thanks', 'thx', 'tq'}
_FILLER = {'kak', 'mas', 'mba', 'mbak', 'pak', 'bu', 'ko', 'ci', 'bang', 'min', 'ya', 'banyak'}
_reading = asyncio.Lock()


class _Message(NamedTuple):
    at: float
    by: Literal['customer', 'staff', 'app']  # app: from the WhatsApp Business app, by a person or its automatic greeting.
    closing: bool = False
    text: str = ''  # Of the app, because its automatic message is the same every time. Never saved.


class _GroupMessage(BaseModel):
    time: AwareDatetime
    sender: str
    sender_jid: str | None
    text: str | None


class _Group(BaseModel):
    chat_jid: str
    chat_name: str
    messages: list[_GroupMessage]


class _GroupPage(BaseModel):
    next_page: int | None
    messages_by_chat: list[_Group]


class _Match(BaseModel):
    chat: str
    customer_id: str = Field(pattern=r'^\d{1,19}$')
    customer: str


class _Matches(BaseModel):
    """What ERP's `customer_match` says: the chats that belong to this employee's own customers."""

    employee_id: str = Field(pattern=r'^\d{1,19}$')
    matches: list[_Match]


class _ZernioError(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


async def shared_connections() -> dict[str, dict]:
    """The MCP connections that a job can read by itself, because the key is in the connection and not with a person."""
    return {
        id: connection
        for connection in await Config.get('tool_server.connections') or ()
        if connection.get('type') == 'mcp' and connection.get('auth_type', 'bearer') in ('bearer', 'none')
        and (connection.get('config') or {}).get('enable') and (id := (connection.get('info') or {}).get('id'))
    }


async def _chosen() -> dict[str, dict]:
    from open_webui.utils.wilo_sources import SOURCES_KEY

    # Configuration imports can bypass the settings form.
    setting = (await Config.get(SOURCES_KEY) or {}).get(WAITING) or {}
    if setting.get('mode') not in ('shadow', 'on'):
        return {}
    shared = await shared_connections()
    return {id: shared[id] for id in setting.get('connections') or () if id in shared}


async def read_due_chats(app) -> None:
    """Every ten minutes, Monday to Saturday. From 06.30, so that the first check of the day at 07.00 can use it."""
    now = datetime.now(WIB)
    if _reading.locked() or now.weekday() == 6 or not clock(6, 30) <= now.time() < clock(18):
        return
    try:
        async with _reading:
            for id, connection in (await _chosen()).items():
                if (state := await _claim(id, int(time()))) is None:
                    continue
                try:
                    async with asyncio.timeout(_ROUND_SECONDS):
                        if urlsplit(connection.get('url') or '').hostname == 'mcp.zernio.com':
                            await _read_zernio(connection, state)
                        else:
                            await _read_groups(app, id, connection, state)
                except Exception as error:
                    # The error can hold a phone number or a key. Log only what kind it was.
                    log.warning('Wilo could not read WhatsApp through %s: %s', id, type(error).__name__)
                # After an error too. What was read is right, and the next round goes on from there.
                async with get_async_db() as db:
                    await db.execute(update(WiloChannel).where(WiloChannel.id == id).values(state=state))
                    await db.commit()
    except Exception:
        log.warning('Wilo WhatsApp check failed')


async def _claim(id: str, now: int) -> dict | None:
    """What the last round saved, or None when it is not time yet or another worker has it."""
    async with get_async_db() as db:
        if channel := await db.get(WiloChannel, id):
            state = channel.state
            claimed = await db.execute(
                update(WiloChannel).where(WiloChannel.id == id, WiloChannel.next_read_at <= now)
                .values(next_read_at=now + READ_SECONDS)
            )
            if not claimed.rowcount:
                return None
        else:
            state = {}
            db.add(WiloChannel(id=id, next_read_at=now + READ_SECONDS, state=state))
        try:
            await db.commit()
        except IntegrityError:
            return None
    return state


async def forget_channels(keep: list[str]) -> None:
    """Drop what was read through a connection that is not used for this any more."""
    async with get_async_db() as db:
        await db.execute(delete(WiloChannel).where(WiloChannel.id.not_in(keep)))
        await db.commit()


def _unanswered(messages) -> tuple[list[int] | None, bool]:
    """Oldest first: when the open wait began and its last message, and whether an answer was there to begin after."""
    wait, answered, automatic = None, False, set()
    for message in messages:
        if message.by == 'customer':
            if not message.closing:
                wait = [wait[0] if wait else int(message.at), int(message.at)]
        # The app greets by itself right after the first message, and can repeat that text. Anything else is a person.
        elif message.by == 'app' and wait and message.at - wait[0] <= _GREETING_SECONDS:
            automatic |= {message.text} - {''}
        elif message.by == 'staff' or wait and message.text not in automatic:
            wait, answered = None, True
    return wait, answered


def _recent(part: dict, oldest: int) -> dict[str, list]:
    """Who waited after the last round. Not a wait of which even the last message is too old to be read again."""
    return {id: row for id, row in part.get('waiting', {}).items() if row[2] >= oldest}


def _row(who: str, wait: list[int], answered: bool, before: list | None) -> list:
    """Without an answer it is still the wait of last time, also when its first message is too old to be read again."""
    began, last = wait
    return [who, min(began, before[1]) if before and not answered else began, last]


def _closing(text: str) -> bool:
    """Only thanks or okay, or nothing but emoji. Nobody has to answer that."""
    words = re.findall(r'\w+', text.lower().replace('terima kasih', 'makasih').replace('thank you', 'thanks'))
    if not words:
        return any(unicodedata.category(char) == 'So' for char in text)
    return not _CLOSING.isdisjoint(words) and _CLOSING | _FILLER >= set(words)


class _Zernio:
    def __init__(self, key: str):
        self.headers, self.next_at = bearer_auth_header(key), 0.0

    async def get(self, path: str, **query) -> dict:
        await asyncio.sleep(self.next_at - monotonic())
        self.next_at = monotonic() + ZERNIO_SPACING
        session = await get_session()
        async with session.get(
            ZERNIO_API + path, params=query, headers=self.headers, allow_redirects=False, timeout=_ZERNIO_TIMEOUT
        ) as response:
            if response.status != 200:
                raise _ZernioError(response.status)
            return await response.json()

    async def pages(self, path: str, **query):
        while True:
            page = await self.get(path, **query)
            yield page
            if not page['pagination']['hasMore']:
                return
            if (following := page['pagination']['nextCursor']) == query.get('cursor'):
                raise ValueError('Zernio repeated a page')
            query['cursor'] = following


async def _read_zernio(connection: dict, state: dict) -> None:
    api = _Zernio(connection.get('key') or '')
    accounts = [row async for page in api.pages('/accounts', platform='whatsapp') for row in page['data']]
    for id in state.keys() - {row['id'] for row in accounts}:
        del state[id]
    if not accounts:
        state['none'] = {'waiting': {}, 'read_at': int(time())}  # An empty state would mean that it was never read.
    connected = {row['id']: state.setdefault(row['id'], {'waiting': {}}) for row in accounts if row['status'] == 'connected'}
    for id, part in connected.items():
        try:
            await _read_account(api, id, part)
        except Exception as error:
            if isinstance(error, _ZernioError) and error.status == 429:
                raise  # Too many requests. The other numbers wait for the next round too.
            log.warning('Wilo could not read a WhatsApp number in Zernio: %s', type(error).__name__)


async def _read_account(api: _Zernio, account: str, part: dict) -> None:
    """Zernio lists what changed, oldest change first. `since` moves along, so a round that stops goes on from there."""
    oldest, failed = int(time()) - KEEP_SECONDS, 0
    part['waiting'] = _recent(part, oldest)
    again = {id: row for id, row in part.get('again', {}).items() if row[1] >= oldest}
    part['again'] = dict(again)
    since = part.get('since') or datetime.fromtimestamp(int(time()) - _FIRST_SECONDS, UTC).isoformat()
    async for page in api.pages('/conversations', platform='whatsapp', accountId=account, limit=100, updatedSince=since):
        if page['meta']['accountsFailed']:
            raise ValueError('Zernio could not read the number')
        for chat in page['data']:
            phone = (chat.get('participantId') or '').removeprefix('+')
            # Groups come from the other connection. An ID that is no phone number cannot be found in V3.
            if not chat.get('isGroup') and re.fullmatch(r'[1-9][0-9]{7,14}', phone):
                failed = 0 if await _read_chat(api, part, chat['id'], phone, oldest) else failed + 1
            part['since'] = chat.get('updatedAt') or part.get('since')
            if failed == _FAILURES:
                raise ValueError('Zernio could not give the messages')
        last = page
    part['since'], part['read_at'] = last['sync']['nextUpdatedSince'], int(time())
    for id, (phone, _) in again.items():
        if id in part['again']:
            await _read_chat(api, part, id, phone, oldest)


async def _read_chat(api: _Zernio, part: dict, id: str, phone: str, oldest: int) -> bool:
    """False when its messages could not be read. What was known about it stays, and the next rounds try again."""
    messages = []
    try:
        async for page in api.pages(f'/conversations/{quote(id, safe="")}/messages', sort='sent-desc', limit=20):
            messages += filter(None, map(_zernio_message, page['data']))
            wait, answered = _unanswered(message for message in reversed(messages) if message.at >= oldest)
            if answered or messages and messages[-1].at < oldest:
                break
    except Exception as error:
        if isinstance(error, _ZernioError) and error.status == 429:
            raise
        part['again'].setdefault(id, [phone, int(time())])
        return False
    part['again'].pop(id, None)
    before = part['waiting'].pop(id, None)
    if wait:
        part['waiting'][id] = _row(phone, wait, answered, before)
    return True


def _zernio_message(row: dict) -> _Message | None:
    """None for what is no answer and needs none: a broadcast, a workflow, and what was deleted or never arrived."""
    at = row.get('sentAt') or row.get('createdAt')
    if not at or row.get('isDeleted') or row.get('deletedAt') or row.get('deliveryStatus') in ('failed', 'deleted'):
        return None
    at = datetime.fromisoformat(at).timestamp()
    if row['direction'] == 'incoming':
        files = {file.get('type') for file in row.get('attachments') or ()}
        return _Message(at, 'customer', files == {'sticker'} or not files and _closing(row.get('message') or ''))
    by = {'human': 'staff', 'api': 'staff', None: 'app'}.get(row.get('sentVia'))
    return _Message(at, by, text=row.get('message') or '') if by else None


async def _read_groups(app, id: str, connection: dict, state: dict) -> None:
    from open_webui.utils.automations import _build_request
    from open_webui.utils.tools import _connect_mcp_server

    now = datetime.fromtimestamp(int(time()), UTC)
    oldest = int(now.timestamp()) - KEEP_SECONDS
    names, messages, page = {}, defaultdict(list), 0
    client, _ = await _connect_mcp_server(_build_request(app), id, None, {}, connection)
    try:
        while page is not None:
            result = await client.call_tool_raw('list_messages_in_range', {
                'since': datetime.fromtimestamp(oldest, UTC).isoformat(), 'until': now.isoformat(),
                'groups_only': True, 'limit': 1000, 'page': page,
            })
            if result.get('isError'):
                raise ValueError('The groups could not be listed')
            answer = _GroupPage.model_validate_json(result['content'][0]['text'])
            for group in answer.messages_by_chat:
                names[group.chat_jid] = sanitize_data_for_db(' '.join(group.chat_name.split()))[:_NAME]
                messages[group.chat_jid] += group.messages
            page = answer.next_page
        # It answers from its own copy, also while its phone is offline. Only a question to WhatsApp itself tells. One group
        # can refuse, when the number left it.
        for jid in sorted(messages, key=lambda jid: messages[jid][-1].time, reverse=True)[:3]:
            if not (await client.call_tool_raw('list_group_members', {'chat_jid': jid})).get('isError'):
                break
        else:
            if messages:
                raise ConnectionError('WhatsApp Internal is offline')
    finally:
        await client.disconnect()

    markings = {jid: found[1].upper() for jid, name in names.items() if (found := _MARKING.search(name))}
    # ponytail: WhatsApp often hides the numbers of group members, so whoever writes in the groups of two customers, or in
    # a group without a customer, is staff. Someone who writes in one customer's group only counts as the customer. If the
    # test shows many of those, let the admin mark who is staff.
    places = defaultdict(set)
    for jid, rows in messages.items():
        for row in rows:
            places[row.sender_jid].add(markings.get(jid, jid))
    staff = {sender for sender, seen in places.items() if len(seen) > 1}
    before, waiting = _recent(state.get('groups', {}), oldest), {}
    for jid in markings:
        wait, answered = _unanswered(
            _Message(row.time.timestamp(), 'staff' if row.sender == 'Me' or row.sender_jid in staff else 'customer',
                     row.text == '[Sticker]' or _closing(row.text or ''))
            for row in messages[jid]
        )
        if wait:
            waiting[jid] = _row(names[jid], wait, answered, before.get(jid))
    state['groups'] = {
        'read_at': int(now.timestamp()), 'waiting': waiting,
        'unmarked': sorted(name for jid, name in names.items() if jid not in markings)[:_UNMARKED],
    }


def _two_working_hours_ago(now: datetime, holidays) -> float:
    """Working hours are 08.00 to 17.00, Monday to Saturday, not on days off."""
    left, day = _WAIT_SECONDS, now.date()
    while True:
        if day.weekday() != 6 and day.isoformat() not in holidays:
            opens = datetime.combine(day, clock(8), WIB)
            closes = min(now, opens.replace(hour=17))
            worked = (closes - opens).total_seconds()
            if worked > left:
                return closes.timestamp() - left
            left -= max(worked, 0)
        day -= DAY


async def waiting_customers(client, connections: list[str], now: datetime) -> tuple[str, dict]:
    """This employee's own customers who wait longer than two working hours, in the shape of ERP's other sources."""
    async with get_async_db() as db:
        channels = await db.scalars(select(WiloChannel).where(WiloChannel.id.in_(connections)))
        states = {channel.id: channel.state for channel in channels}
    before = _two_working_hours_ago(now, await Config.get(HOLIDAYS_KEY) or ())
    chats, kept = [], []
    for connection in connections:
        # Until the first round of a connection or a number is done, nobody knows who is still missing.
        if not states.get(connection):
            kept.append(f'{connection}:')
        for number, part in states.get(connection, {}).items():
            if not part.get('read_at'):
                kept.append(f'{connection}:{number}:')
                continue
            stale = part['read_at'] <= now.timestamp() - FRESH_SECONDS
            for id, (chat, began, _) in part['waiting'].items():
                key = f'{connection}:{number}:{id}:{began}'
                if stale or id in part.get('again', ()):
                    kept.append(key)  # It could not be read, often right after someone answered.
                elif began < before:
                    chats.append((began, key, chat))
    chats.sort()
    asked, customers = list(dict.fromkeys(chat for _, _, chat in chats)), {}
    for start in range(0, len(asked) or 1, _MATCH):  # Also without any, because the answer says who this employee is.
        result = await client.call_tool_raw('customer_match', {'chats': asked[start:start + _MATCH]})
        if result.get('isError'):
            raise ValueError('ERP could not match the chats')
        answer = _Matches.model_validate(sanitize_data_for_db(result.get('structuredContent')))
        for match in answer.matches:
            customers.setdefault(match.chat, match)
    items = []
    for began, key, chat in chats:
        if match := customers.get(chat):
            at = datetime.fromtimestamp(began, WIB)
            items.append({
                'key': key, 'record_id': match.customer_id, 'label': '' if chat.isdigit() else chat,
                'customer_id': match.customer_id, 'customer': match.customer, 'state': at.isoformat(),
                'date': at.date().isoformat(), 'count': 0, 'owing': 0,
            })
    return answer.employee_id, {'source': WAITING, 'status': 'ok', 'truncated': False, 'items': items, 'kept': kept}


async def channels_report() -> list[dict]:
    """For the admin: the connections that can be chosen, and what the last round of each found."""
    async with get_async_db() as db:
        states = {channel.id: list(channel.state.values()) for channel in await db.scalars(select(WiloChannel))}
    return [
        {
            'id': id, 'name': connection['info'].get('name') or id,
            'read_at': max((part.get('read_at', 0) for part in states.get(id, ())), default=0) or None,
            'waiting': sum(len(part['waiting']) for part in states.get(id, ())),
            'unmarked': [name for part in states.get(id, ()) for name in part.get('unmarked', ())],
        }
        for id, connection in (await shared_connections()).items()
    ]
