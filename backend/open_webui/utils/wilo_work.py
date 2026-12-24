"""Keep an employee's own V3 requests in step with ERP. Reads as that employee and never calls a model."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat
from open_webui.models.config import Config
from open_webui.models.wilo import WiloEmployee, WiloItem
from open_webui.utils.wilo import WIB, _eligible_servers, _owner_model, literal_text

log = logging.getLogger(__name__)

REQUESTS_KEY = 'wilo.requests'
RequestsMode = Literal['off', 'shadow', 'on']
CHECK_SECONDS = 30 * 60
LOOKBACK_SECONDS = 7 * 86400
KEEP_CLOSED_SECONDS = 30 * 86400
# A change made while the last check was running is read again.
OVERLAP_SECONDS = 3600
_PAGE = 100
_MAX_PAGES = 10
_BRIEF_LINES = 5
_TASK_URL = 'https://work.wilopocargo.com/task/{}/detail'
_checking = asyncio.Lock()


class _Task(BaseModel):
    id: str = Field(pattern=r'^\d{1,19}$')
    name: str
    status: Literal['created', 'resolved']
    kind: str
    creator_name: str
    assigned_at: AwareDatetime | None
    resolved_at: AwareDatetime | None


class _Pagination(BaseModel):
    has_next: bool
    next_cursor: str | None = None


class _TaskPage(BaseModel):
    employee_id: str = Field(pattern=r'^\d{1,19}$')
    items: list[_Task]
    pagination: _Pagination


async def requests_mode() -> RequestsMode:
    # Configuration imports can bypass the settings form.
    mode = await Config.get(REQUESTS_KEY)
    return mode if mode in ('shadow', 'on') else 'off'


async def check_due_requests(app) -> None:
    """Check employees one after another. A failed check changes nothing and is tried again next time."""
    from open_webui.utils.automations import _build_request

    try:
        now = datetime.now(WIB)
        if now.weekday() == 6 or not 7 <= now.hour < 18 or await requests_mode() == 'off' or _checking.locked():
            return
        async with _checking:
            request = _build_request(app)
            for user_id in await _due_employees(int(time())):
                if await _claim(user_id, int(time())):
                    try:
                        await check_requests(request, user_id)
                    except Exception as error:
                        # The error can hold request titles or a token. Log only what kind it was.
                        log.warning('Wilo could not check V3 requests: %s', type(error).__name__)
    except Exception:
        log.warning('Wilo request check failed')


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


async def check_soon(user_id: str) -> None:
    """Show the list shortly after ERP is connected, instead of at the next half hour."""
    if await requests_mode() == 'off':
        return
    now = int(time())
    async with get_async_db() as db:
        await db.execute(
            update(WiloEmployee)
            .where(
                WiloEmployee.user_id == user_id,
                or_(WiloEmployee.checked_at.is_(None), WiloEmployee.checked_at < now - 2 * CHECK_SECONDS),
                # The chat asks for its connections often. Do not check more than once a minute.
                WiloEmployee.next_check_at <= now + CHECK_SECONDS - 60,
            )
            .values(next_check_at=now)
        )
        await db.commit()


async def check_requests(request, user_id: str) -> None:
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
    changed_at = max(started_at, (employee.checked_at or 0) - OVERLAP_SECONDS)
    async with asyncio.timeout(60):
        try:
            connected = await connect_mcp_server(request, connection['info']['id'], user, {})
        except MCPAuthRequiredError:
            return  # Not connected, or the sign-in expired. Wilo's chat already offers to connect.
        if not connected:
            return
        client, specs = connected
        try:
            if not any(spec['name'] == 'task_list' for spec in specs):
                return
            employee_id, opened = await _read_tasks(client, 'created', started_at)
            closed_id, closed = await _read_tasks(client, 'resolved', changed_at)
        finally:
            await client.disconnect()
    if closed_id != employee_id:
        raise ValueError('ERP answered for two employees')
    # A request closed between the two reads is in both lists, and closed is the newer answer.
    await _save(user_id, employee_id, [*opened, *closed], started_at, now)


async def _read_tasks(client, status: str, since: int) -> tuple[str, list[_Task]]:
    """Return every matching task or raise. A partial list would close requests that are still open."""
    arguments = {
        'scope': 'own', 'assigned_to_me': True, 'status': status, 'limit': _PAGE,
        'changed_since': datetime.fromtimestamp(since, UTC).isoformat(),
    }
    tasks = []
    for _ in range(_MAX_PAGES):
        result = await client.call_tool_raw('task_list', arguments)
        if result.get('isError'):
            raise ValueError('ERP refused the request list')
        page = _TaskPage.model_validate(result.get('structuredContent'))
        if any(task.status != status for task in page.items):
            raise ValueError('ERP returned another status')
        tasks.extend(page.items)
        if not page.pagination.has_next:
            return page.employee_id, tasks
        if not page.pagination.next_cursor:
            break
        arguments['cursor'] = page.pagination.next_cursor
    raise ValueError('ERP returned an incomplete list')


async def _save(user_id: str, employee_id: str, tasks: list[_Task], started_at: int, now: int) -> None:
    async with get_async_db() as db:
        employee = await db.get(WiloEmployee, user_id)
        if not employee:
            return  # The account was deleted during the check.
        if await db.scalar(
            select(WiloEmployee.user_id).where(
                WiloEmployee.erp_employee_id == employee_id, WiloEmployee.user_id != user_id
            )
        ):
            log.warning('Wilo: two accounts use the same V3 login. The first one keeps it')
            return
        if employee.erp_employee_id not in (None, employee_id):
            # They signed in to V3 as someone else, so the saved requests are not theirs. Start over.
            await db.execute(delete(WiloItem).where(WiloItem.user_id == user_id))
            employee.erp_employee_id = employee_id
            employee.started_at = employee.checked_at = None
            employee.next_check_at = now
            await db.commit()
            return

        saved = {item.source_key: item for item in await db.scalars(select(WiloItem).where(WiloItem.user_id == user_id))}
        seen = set()
        for task in tasks:
            if task.assigned_at is None or (assigned_at := int(task.assigned_at.timestamp())) < started_at:
                continue
            key = f'v3_task:{task.id}'
            seen.add(key)
            if key not in saved:
                saved[key] = WiloItem(id=str(uuid4()), user_id=user_id, source_key=key, first_seen_at=now)
                db.add(saved[key])
            item = saved[key]
            item.title = ' '.join(task.name.split()) or 'Permintaan tanpa judul'
            item.data = {'from': ' '.join(task.creator_name.split()), 'kind': task.kind}
            item.started_at = assigned_at
            item.last_seen_at = now
            if task.status == 'resolved':
                item.status = 'done'
                item.done_at = int(task.resolved_at.timestamp()) if task.resolved_at else now
            else:
                item.status, item.done_at = 'open', None
        for key, item in saved.items():
            if key not in seen and item.status == 'open':
                item.status = 'removed'  # Deleted in V3, or given to a colleague.
            if item.status != 'open' and (item.done_at or item.last_seen_at) < now - KEEP_CLOSED_SECONDS:
                if item in db.new:
                    db.expunge(item)
                else:
                    await db.delete(item)
        employee.erp_employee_id = employee_id
        employee.started_at = started_at
        employee.checked_at = now
        await db.commit()


async def requests_view(user_id: str) -> dict | None:
    """The employee's own list, or None while the list is off or in shadow."""
    if await requests_mode() != 'on':
        return None
    today = datetime.now(WIB).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = int((today - timedelta(days=today.weekday())).timestamp())
    async with get_async_db() as db:
        employee = await db.get(WiloEmployee, user_id)
        items = list(
            await db.scalars(
                select(WiloItem)
                .where(
                    WiloItem.user_id == user_id,
                    or_(WiloItem.status == 'open', (WiloItem.status == 'done') & (WiloItem.done_at >= monday)),
                )
                .order_by(WiloItem.started_at, WiloItem.source_key)
            )
        )
    return {
        'checked_at': employee.checked_at if employee else None,
        'open': [
            {
                'id': item.id,
                'title': item.title,
                'from': item.data['from'],
                'since': item.started_at,
                'url': _TASK_URL.format(item.source_key.removeprefix('v3_task:')),
            }
            for item in items
            if item.status == 'open'
        ],
        'done_this_week': sum(item.status == 'done' for item in items),
    }


async def brief_requests(user_id: str, now: datetime) -> str | None:
    """Lines for the morning brief, from the saved list. ERP and the model are not needed here."""
    view = await requests_view(user_id)
    if not view or view['checked_at'] is None:
        return None
    if behind := (now.date() - datetime.fromtimestamp(view['checked_at'], WIB).date()).days:
        # Never present an old list as today's, and stop mentioning V3 once they have left it for a week.
        return None if behind > 7 else (
            'Saya belum bisa cek permintaan di V3 hari ini. '
            'Coba sambungkan ulang ERP, atau lihat data terakhir di Aktivitas.'
        )
    if not (opened := view['open']):
        return None
    lines = [f'Ada {len(opened)} permintaan yang belum selesai di V3:']
    for item in opened[:_BRIEF_LINES]:
        days = (now.date() - datetime.fromtimestamp(item['since'], WIB).date()).days
        age = 'masuk hari ini' if days == 0 else 'sejak kemarin' if days == 1 else f'sudah {days} hari'
        sender = item['from'] and f', dari {literal_text(item["from"])}'
        lines.append(f'- [{literal_text(item["title"])}]({item["url"]}){sender}, {age}')
    if len(opened) > _BRIEF_LINES:
        lines.append(f'- {len(opened) - _BRIEF_LINES} lainnya di Aktivitas')
    return '\n'.join(lines)
