"""Keep an employee's own V3 requests in step with ERP. Reads as that employee and never calls a model."""

import asyncio
import logging
from datetime import UTC, date, datetime
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat, _wilo_chat_id
from open_webui.models.config import Config
from open_webui.models.oauth_sessions import OAuthSessions
from open_webui.models.wilo import WiloAction, WiloBlocker, WiloDevice, WiloEmployee, WiloItem, WiloQuestion, WiloRule, WiloTip
from open_webui.utils.misc import sanitize_data_for_db
from open_webui.utils.wilo import WIB, _eligible_servers, _owner_model, literal_text
from open_webui.utils.wilo_actions import brief_actions
from open_webui.utils.wilo_ask import brief_questions
from open_webui.utils.wilo_blockers import BLOCKERS_KEY, brief_blockers
from open_webui.utils.wilo_numbers import waiting_proposals
from open_webui.utils.wilo_push import send_native_push
from open_webui.utils.wilo_sources import (
    SHOWN_SECONDS,
    brief_sources,
    read_sources,
    save_sources,
    source_modes,
    sources_view,
)
from open_webui.utils.wilo_targets import (
    DAY,
    SOURCE,
    TASK_URL,
    age_text,
    day_text,
    load_company,
    names_of,
    target_news,
)
from open_webui.utils.wilo_tips import DRAFT_SECONDS, brief_tips

log = logging.getLogger(__name__)

REQUESTS_KEY = 'wilo.requests'
RequestsMode = Literal['off', 'shadow', 'on']
CHECK_SECONDS = 30 * 60
# A failed check at 07.00 must be repaired before the brief at 07.30.
RETRY_SECONDS = 5 * 60
SOURCES_SECONDS = 20  # ERP needs at most 15 for all of them.
LOOKBACK_SECONDS = 7 * 86400
# Last month's score needs every request that was due in it, and a deadline can be 30 working days.
KEEP_CLOSED_SECONDS = 120 * 86400
# A change made while the last check was running is read again.
OVERLAP_SECONDS = 3600
_PAGE = 100
_MAX_PAGES = 10
_BRIEF_LINES = 5
_checking = asyncio.Lock()
_forget_at = 0


class _Task(BaseModel):
    id: str = Field(pattern=r'^\d{1,19}$')
    name: str
    status: Literal['created', 'resolved']
    kind: str
    creator_name: str
    assignee_name: str
    assigned_to_me: bool
    created_at: AwareDatetime | None
    assigned_at: AwareDatetime | None
    resolved_at: AwareDatetime | None


class _Pagination(BaseModel):
    has_next: bool
    next_cursor: str | None = None


class _TaskPage(BaseModel):
    employee_id: str = Field(pattern=r'^\d{1,19}$')
    items: list[_Task]
    pagination: _Pagination


class _Refused(Exception):
    """ERP answered that this employee may not read tasks. An outage is not a refusal."""


async def requests_mode() -> RequestsMode:
    # Configuration imports can bypass the settings form.
    mode = await Config.get(REQUESTS_KEY)
    return mode if mode in ('shadow', 'on') else 'off'


async def check_due_requests(app) -> None:
    """Check employees one after another. A failed check changes nothing and is tried again in five minutes."""
    global _forget_at
    from open_webui.utils.automations import _build_request

    if _checking.locked():
        return
    try:
        async with _checking:
            if time() >= _forget_at:
                _forget_at = time() + 3600
                await _forget(int(time()))
            now = datetime.now(WIB)
            if now.weekday() == 6 or not 7 <= now.hour < 18:
                return
            request = _build_request(app)
            for user_id in await _due_employees(int(time())):
                if await requests_mode() == 'off':
                    return
                if await _claim(user_id, int(time())):
                    try:
                        await check_requests(request, user_id)
                    except Exception as error:
                        # The error can hold request titles or a token. Log only what kind it was.
                        log.warning('Wilo could not check V3 requests: %s', type(error).__name__)
                        await _check_by(user_id, int(time()) + RETRY_SECONDS)
    except Exception:
        log.warning('Wilo request check failed')


async def _forget(now: int) -> None:
    """Drop everything of people who deleted Wilo's chat, what closed or was last seen over 120 days ago, and old drafts."""
    started = exists().where(Chat.user_id == WiloEmployee.user_id, Chat.wilo_next_brief_at.is_not(None))
    async with get_async_db() as db:
        await db.execute(delete(WiloEmployee).where(~started))
        await db.execute(
            delete(WiloItem).where(
                or_(
                    WiloItem.user_id.not_in(select(WiloEmployee.user_id)),
                    func.coalesce(WiloItem.done_at, WiloItem.last_seen_at) < now - KEEP_CLOSED_SECONDS,
                )
            )
        )
        uses_wilo = exists().where(Chat.user_id == WiloBlocker.author_id, Chat.wilo_next_brief_at.is_not(None))
        await db.execute(
            delete(WiloBlocker).where(or_(~uses_wilo, WiloBlocker.ended_at < now - KEEP_CLOSED_SECONDS))
        )
        uses_wilo = exists().where(Chat.user_id == WiloDevice.user_id, Chat.wilo_next_brief_at.is_not(None))
        await db.execute(delete(WiloDevice).where(~uses_wilo))
        uses_wilo = exists().where(Chat.user_id == WiloTip.author_id, Chat.wilo_next_brief_at.is_not(None))
        await db.execute(
            delete(WiloTip).where(WiloTip.team_id.is_(None), or_(~uses_wilo, WiloTip.created_at < now - DRAFT_SECONDS))
        )
        await db.execute(delete(WiloAction).where(WiloAction.at < now - KEEP_CLOSED_SECONDS))
        uses_wilo = select(Chat.user_id).where(Chat.wilo_next_brief_at.is_not(None))
        await db.execute(delete(WiloRule).where(or_(
            WiloRule.user_id.not_in(uses_wilo), WiloRule.until < datetime.fromtimestamp(now - 86400, WIB).date().isoformat()
        )))
        last = func.coalesce(WiloQuestion.answered_at, WiloQuestion.asked_at)
        await db.execute(delete(WiloQuestion).where(or_(
            WiloQuestion.author_id.not_in(uses_wilo), WiloQuestion.to_user_id.not_in(uses_wilo),
            last < now - KEEP_CLOSED_SECONDS,
        )))
        await db.commit()


async def _due_employees(now: int) -> list[str]:
    # A positive brief time means the employee started Wilo and did not pause it.
    async with get_async_db() as db:
        return list(
            await db.scalars(
                select(Chat.user_id)
                .outerjoin(WiloEmployee, WiloEmployee.user_id == Chat.user_id)
                .where(
                    Chat.wilo_next_brief_at > 0,
                    or_(WiloEmployee.user_id.is_(None), WiloEmployee.next_check_at <= now),
                )
                .order_by(WiloEmployee.next_check_at)
            )
        )


async def _claim(user_id: str, now: int) -> bool:
    async with get_async_db() as db:
        claimed = await db.execute(
            update(WiloEmployee)
            .where(WiloEmployee.user_id == user_id, WiloEmployee.next_check_at <= now)
            .values(next_check_at=now + CHECK_SECONDS)
        )
        if not claimed.rowcount:
            db.add(WiloEmployee(user_id=user_id, next_check_at=now + CHECK_SECONDS))
        try:
            await db.commit()
        except IntegrityError:
            return False  # Another worker has it.
    return True


async def _check_by(user_id: str, at: int, *conditions) -> None:
    """Bring an employee's next check forward to this time."""
    async with get_async_db() as db:
        await db.execute(
            update(WiloEmployee)
            .where(WiloEmployee.user_id == user_id, WiloEmployee.next_check_at > at, *conditions)
            .values(next_check_at=at)
        )
        await db.commit()


async def check_soon(user_id: str) -> None:
    """Read V3 a minute after ERP is connected. The chat calls this each time it opens, so never more often."""
    if await requests_mode() == 'off':
        return
    now = int(time())
    await _check_by(
        user_id,
        now + 60,
        or_(
            WiloEmployee.checked_at.is_(None),
            WiloEmployee.checked_at < now - 2 * CHECK_SECONDS,
            WiloEmployee.refused_at.is_not(None),
        ),
    )


async def _erp_sign_in(user, model) -> int | None:
    """When their current ERP sign-in began, 0 without a live one, or None when the preset does not offer them ERP."""
    connection = (await _eligible_servers(user, model, ('erp',))).get('erp')
    if not connection:
        return None
    # ERP refusing the refresh token empties the session. An outage leaves it as it was. Signing in makes a new one.
    session = await OAuthSessions.get_session_by_provider_and_user_id(f'mcp:{connection["info"]["id"]}', user.id)
    return session.created_at if session and session.token else 0


async def check_requests(request, user_id: str) -> None:
    try:
        await _check_requests(request, user_id)
    except _Refused:
        # Hide the saved list now. A proxy can answer the same way, so look again in five minutes the first time.
        now = int(time())
        async with get_async_db() as db:
            await db.execute(
                update(WiloEmployee)
                .where(WiloEmployee.user_id == user_id, WiloEmployee.refused_at.is_(None))
                .values(refused_at=now, next_check_at=now + RETRY_SECONDS)
            )
            await db.commit()


async def _check_requests(request, user_id: str) -> None:
    from open_webui.utils.mcp.client import MCPConnectionHTTPError
    from open_webui.utils.tools import MCPAuthRequiredError, connect_mcp_server

    user, model = await _owner_model(request, user_id)
    if not model:
        return
    connection = (await _eligible_servers(user, model, ('erp',))).get('erp')
    if not connection:
        return
    async with get_async_db() as db:
        employee = await db.get(WiloEmployee, user_id)
    now = int(time())
    started_at = employee.started_at or now - LOOKBACK_SECONDS
    # What closed longer ago is not kept, so a long absence does not ask for more pages than are allowed.
    changed_at = max(started_at, now - KEEP_CLOSED_SECONDS, (employee.checked_at or 0) - OVERLAP_SECONDS)
    async with asyncio.timeout(60):
        try:
            connected = await connect_mcp_server(request, connection['info']['id'], user, {})
        except MCPAuthRequiredError:
            if await _erp_sign_in(user, model):
                raise  # The sign-in is alive, so ERP is down.
            return  # Wilo's chat already offers to connect.
        except MCPConnectionHTTPError:
            raise _Refused from None  # Only for 401 and 403, after a refresh was tried.
        if not connected:
            return
        client, specs = connected
        try:
            # ERP lists only the tools this employee's V3 permissions allow.
            tasks = any(spec['name'] == 'task_list' for spec in specs)
            employee_id, opened = await _read_tasks(client, 'created', started_at) if tasks else (None, [])
            closed_id, closed = await _read_tasks(client, 'resolved', changed_at) if tasks else (None, [])
            try:
                async with asyncio.timeout(SOURCES_SECONDS):
                    work = await read_sources(client, specs, user_id)
            except Exception as error:
                if not tasks:
                    raise
                # The requests are fine, so keep those. The next check asks again.
                log.warning('Wilo could not read the other sources: %s', type(error).__name__)
                work = None
        finally:
            await client.disconnect()
    if not tasks and (not work or employee.refused_at is None and await _has_requests(user_id)):
        # Someone whose requests disappear may only have a role that is being changed. The next check decides.
        raise _Refused
    if closed_id != employee_id:
        raise ValueError('ERP answered for two employees')
    # A request closed between the two reads is in both lists, and closed is the newer answer.
    await _save(user_id, employee_id or work.employee_id, [*opened, *closed], started_at if tasks else None, now)
    if work:
        await save_sources(user_id, work, now)


async def _has_requests(user_id: str) -> bool:
    async with get_async_db() as db:
        return bool(await db.scalar(
            select(WiloItem.id)
            .where(WiloItem.user_id == user_id, WiloItem.status == 'open', WiloItem.source_key.startswith('v3_', autoescape=True))
            .limit(1)
        ))


async def _read_tasks(client, status: str, since: int) -> tuple[str, list[_Task]]:
    """Return every matching task or raise. A partial list would close requests that are still open."""
    arguments = {
        'scope': 'own', 'status': status, 'limit': _PAGE,
        'changed_since': datetime.fromtimestamp(since, UTC).isoformat(),
    }
    tasks = []
    for _ in range(_MAX_PAGES):
        result = await client.call_tool_raw('task_list', arguments)
        if result.get('isError'):
            if [part.get('text') for part in result.get('content') or ()] == ['not permitted']:
                raise _Refused
            raise ValueError('ERP could not list the requests')
        page = _TaskPage.model_validate(sanitize_data_for_db(result.get('structuredContent')))
        if any(task.status != status for task in page.items):
            raise ValueError('ERP returned another status')
        tasks.extend(page.items)
        if not page.pagination.has_next:
            return page.employee_id, tasks
        if not page.pagination.next_cursor:
            break
        arguments['cursor'] = page.pagination.next_cursor
    raise ValueError('ERP returned an incomplete list')


async def _start_over(db, employee: WiloEmployee) -> None:
    """The saved requests belong to a V3 login this account no longer uses."""
    employee.erp_employee_id = employee.started_at = employee.checked_at = employee.refused_at = None
    await db.flush()  # The employee first, in the same order as deleting an account.
    await db.execute(delete(WiloItem).where(WiloItem.user_id == employee.user_id))
    await _end_blockers(db, employee.user_id)


async def _end_blockers(db, user_id: str) -> None:
    """A blocker ends with its request: closed, given to a colleague, or gone."""
    await db.flush()
    still_open = select(WiloItem.id).where(WiloItem.user_id == user_id, WiloItem.status == 'open')
    await db.execute(
        update(WiloBlocker)
        .where(
            WiloBlocker.author_id == user_id,
            WiloBlocker.ended_at.is_(None),
            WiloBlocker.item_id.is_not(None),
            WiloBlocker.item_id.not_in(still_open),
        )
        .values(status='resolved', ended_at=int(time()))
    )


async def _save(user_id: str, employee_id: str, tasks: list[_Task], started_at: int | None, now: int) -> None:
    """started_at is None for someone who may not read requests, such as Sales."""
    async with get_async_db() as db:
        employee = await db.get(WiloEmployee, user_id)
        if not employee:
            return  # The account was deleted during the check.
        if employee.erp_employee_id not in (None, employee_id):
            # They signed in to V3 as someone else. Read again at once, from this login's own last seven days.
            await _start_over(db, employee)
            employee.next_check_at = now
            await db.commit()
            return
        holder = await db.scalar(
            select(WiloEmployee).where(WiloEmployee.erp_employee_id == employee_id, WiloEmployee.user_id != user_id)
        )
        if holder and (holder.checked_at or 0) > now - LOOKBACK_SECONDS:
            log.warning('Wilo: accounts %s and %s use one V3 login. The first keeps it', holder.user_id, user_id)
            return
        if holder:
            await _start_over(db, holder)  # An account nobody uses any more gives it up.

        requests = or_(*(WiloItem.source_key.startswith(f'{source}:') for source in (SOURCE, 'v3_made')))
        saved = {
            item.source_key: item
            for item in await db.scalars(select(WiloItem).where(WiloItem.user_id == user_id, requests))
        }
        seen = set()
        finished = []
        for task in tasks:
            # A request they gave to someone else waits from the moment they made it.
            source, person, since = (
                (SOURCE, task.creator_name, task.assigned_at) if task.assigned_to_me
                else ('v3_made', task.assignee_name, task.created_at)
            )
            if since is None or since.timestamp() < started_at:
                continue
            done_at = int(task.resolved_at.timestamp()) if task.resolved_at else now
            if task.status == 'resolved' and done_at < now - KEEP_CLOSED_SECONDS:
                continue
            key = f'{source}:{task.id}'
            seen.add(key)
            if key not in saved:
                saved[key] = WiloItem(id=str(uuid4()), user_id=user_id, source_key=key, first_seen_at=now)
                db.add(saved[key])
            item = saved[key]
            if (
                source == 'v3_made' and item.status == 'open'
                and task.status == 'resolved' and done_at >= now - LOOKBACK_SECONDS
            ):
                finished.append((item.id, done_at))
            item.title = ' '.join(task.name.split()) or 'Permintaan tanpa judul'
            item.data = {
                'person': ' '.join(person.split()), 'kind': task.kind,
                'resolved_at': int(task.resolved_at.timestamp()) if task.resolved_at else None,
            }
            if item.started_at != int(since.timestamp()):
                item.excluded_by = item.excluded_why = None  # Given to them again, with a new deadline.
            item.started_at = int(since.timestamp())
            item.last_seen_at = now
            item.status, item.done_at = ('done', done_at) if task.status == 'resolved' else ('open', None)
        numbers = {key.partition(':')[2] for key in seen}
        for key, item in saved.items():
            # Deleted in V3, given to a colleague, or now in their other list.
            if key not in seen and (item.status == 'open' or key.partition(':')[2] in numbers):
                item.status = 'removed'
        employee.erp_employee_id = employee_id
        employee.started_at = started_at
        employee.checked_at = now
        employee.refused_at = None
        await _end_blockers(db, user_id)
        await db.commit()

    # Only transitions from an open request the employee was already waiting for.
    # Do not announce historical results from a first sync, or shadow-mode checks.
    if finished and await requests_mode() == 'on':
        async with get_async_db() as db:
            active = await db.scalar(select(Chat.id).where(Chat.id == _wilo_chat_id(user_id), Chat.wilo_next_brief_at > 0))
        if active:
            key = ','.join(f'{item_id}:{at}' for item_id, at in sorted(finished))
            await send_native_push(
                user_id, f'wilo.finished:{key}', route='activity',
                target={'kind': 'request', 'id': finished[0][0], 'ids': [item_id for item_id, _ in finished]},
            )


def _row(item: WiloItem, case=None) -> dict:
    if case and case.state == 'excluded':
        case = None  # It has no deadline any more.
    return {
        'id': item.id,
        'title': item.title,
        'person': item.data['person'],
        'since': item.started_at,
        'done_at': item.done_at,
        'url': TASK_URL.format(item.source_key.partition(':')[2]),
        'due': case.due.isoformat() if case else None,
        'late': bool(case) and case.state == 'late',
    }


async def requests_view(user, model) -> dict | None:
    """What the employee received and made. None while it is off or in test, or when they are not offered ERP."""
    if await requests_mode() != 'on' or (signed_in_at := await _erp_sign_in(user, model)) is None:
        return None
    now = datetime.now(WIB)
    monday = (now - now.weekday() * DAY).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week_ago = (now - 7 * DAY).timestamp()
    async with get_async_db() as db:
        employee = await db.get(WiloEmployee, user.id)
        checked_at = employee.checked_at if employee and employee.refused_at is None else None
        # Only a check tells whether V3 still shows them these titles. It must have used this sign-in, which can be
        # another V3 login than before, and be recent, because none runs while Wilo is paused.
        listed = bool(signed_in_at) and (checked_at or 0) > max(signed_in_at, now.timestamp() - SHOWN_SECONDS)
        view = {
            'signed_in': bool(signed_in_at), 'listed': listed, 'checked_at': checked_at,
            'since': employee.started_at if employee else None,
            'open': [], 'done_this_week': 0, 'made': [], 'target': None, 'cases': [], 'sources': [],
        }
        if not listed:
            return view
        items = list(
            await db.scalars(
                select(WiloItem)
                .where(WiloItem.user_id == user.id, WiloItem.status != 'removed')
                .order_by(WiloItem.started_at, WiloItem.source_key)
            )
        )
        company = await load_company(db)
        leaders = await names_of(db, {item.excluded_by for item in items if item.excluded_by})
    received = [item for item in items if item.source_key.startswith(f'{SOURCE}:')]
    made = [
        item for item in items
        if item.source_key.startswith('v3_made:') and (item.status == 'open' or item.done_at >= week_ago)
    ]
    # What is still waiting, oldest first. Then what was finished in the last seven days, newest first.
    made.sort(key=lambda item: (item.status == 'done', -(item.done_at or 0)))
    cases = {case.item.id: case for case in company.cases(user.id, items, now)} if company else {}
    opened = [_row(item, cases.get(item.id)) for item in received if item.status == 'open']
    # The nearest deadline first. Requests from before the target have none.
    opened.sort(key=lambda row: row['due'] or '9999')
    team_id = company.home(user.id) if company else None
    span = company.span(team_id, now.date()) if company else None
    return {
        **view,
        'open': opened,
        'done_this_week': sum(item.status == 'done' and item.done_at >= monday for item in received),
        'made': [_row(item) for item in made],
        'sources': sources_view(items, await source_modes(user.id), now),
        'target': company.score(team_id, cases.values(), now.date()) if company else None,
        # Every request behind this period's score, and those a leader left out of any score.
        'cases': [
            {
                **_row(case.item, case), 'state': case.state,
                'excluded_by': leaders.get(case.item.excluded_by, 'pimpinan') if case.item.excluded_by else None,
                'why': case.item.excluded_why,
            }
            for case in sorted(cases.values(), key=lambda case: case.due)
            if case.state == 'excluded' or span and span[1] <= case.due <= span[2] and case.state != 'waiting'
        ],
    }


def _brief_list(heading: str, rows: list[tuple[dict, str]]) -> str:
    """A heading and up to five requests, each with a short note."""
    lines = [heading]
    for item, note in rows[:_BRIEF_LINES]:
        # The chat reads [102] as a citation, not as a link.
        title = item['title'] if any(map(str.isalpha, item['title'])) else f'Permintaan {item["title"]}'
        lines.append(f'- [{literal_text(title)}]({item["url"]}), {note}')
    if len(rows) > _BRIEF_LINES:
        lines.append(f'- {len(rows) - _BRIEF_LINES} lainnya di Aktivitas')
    return '\n'.join(lines)


async def brief_requests(user, model, now: datetime, activity: dict) -> str | None:
    """Lines for the morning brief, from the saved lists. ERP and the model are not needed here.

    Remembers in activity what they cover, so the next brief starts from there.
    """
    told_at = activity.get('targets_at') or (now - DAY).timestamp()
    activity['targets_at'] = int(now.timestamp())
    async with get_async_db() as db:
        company = await load_company(db)
        news = await target_news(db, company, user.id, told_at, now.date()) if company else []
    parts = (
        *map(literal_text, news), company and waiting_proposals(company, user.id), await brief_blockers(user.id, now), await brief_questions(user.id, now), await _brief_lists(user, model, now, activity),
        await brief_actions(user.id, now, activity), await brief_tips(user.id, now, activity),
    )
    return '\n\n'.join(filter(None, parts)) or None


async def _brief_lists(user, model, now: datetime, activity: dict) -> str | None:
    view = await requests_view(user, model)
    if not view or view['checked_at'] is None:
        return None
    behind = (now.date() - datetime.fromtimestamp(view['checked_at'], WIB).date()).days
    if behind > 7:
        return None  # They have left V3 for a week. Stop mentioning it.
    if not view['signed_in']:
        return 'Sambungan ERP kamu sudah berakhir. Sambungkan lagi di chat ini supaya permintaan di V3 muncul.'
    if behind:
        # Never present an old list as today's. Before 07.30, after 18.00 and on Sunday no check has failed yet.
        if now.weekday() == 6 or not 7.5 <= now.hour + now.minute / 60 < 18:
            return None
        return 'Aku belum bisa cek permintaan di V3 hari ini.' + (
            ' Data terakhir ada di Aktivitas.' if view['listed'] else ''
        )
    if not view['listed']:
        return None  # They signed in again after today's check. The next brief with a list tells what was finished.

    def note(item, person: str) -> str:
        when = age_text(item['since'], now)
        if item['due']:
            due = date.fromisoformat(item['due'])
            left = (due - now.date()).days
            when = (
                f'lewat batas sejak {day_text(due, now.date())}' if left < 0
                else 'batas hari ini' if left == 0 else 'batas besok' if left == 1
                else f'batas {day_text(due, now.date())}'
            )
        return f'{person}, {when}' if person else when

    since = view['since'] and day_text(datetime.fromtimestamp(view['since'], WIB).date(), now.date())
    parts = []
    if opened := view['open']:
        late = sum(item['due'] is not None and item['due'] < now.date().isoformat() for item in opened)
        parts.append(_brief_list(
            f'Ada {len(opened)} permintaan yang belum selesai di V3{f", {late} lewat batas" if late else ""} '
            f'(yang masuk sebelum {since} tidak dihitung):',
            [(item, note(item, item['person'] and f'dari {literal_text(item["person"])}')) for item in opened],
        ))
        if late and await Config.get(BLOCKERS_KEY):
            parts.append('Ada yang macet? Buka Aktivitas dan pilih **Ada kendala** di permintaannya.')
    # Finished since the check behind the last list. V3 may have been down in between, or Wilo paused.
    told_at = activity.get('requests_at') or (now - DAY).timestamp()
    activity['requests_at'] = view['checked_at']
    waiting = [item for item in view['made'] if not item['done_at']]
    finished = [item for item in view['made'] if item['done_at'] and item['done_at'] >= told_at]
    if waiting or finished:
        counts = [f'{len(finished)} baru selesai'] * bool(finished) + [f'{len(waiting)} belum selesai'] * bool(waiting)
        parts.append(_brief_list(
            f'Dari permintaan yang kamu buat di V3 sejak {since}, {" dan ".join(counts)}:',
            [(item, 'sudah selesai') for item in finished]
            + [
                (item, note(item, f'di {literal_text(item["person"])}' if item['person'] else 'belum ada penerima'))
                for item in waiting
            ],
        ))
    parts.append(await brief_sources(user.id, now, activity))
    return '\n\n'.join(filter(None, parts)) or None
