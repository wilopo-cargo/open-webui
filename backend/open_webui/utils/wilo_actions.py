"""What people let a chat do in V3, after they approved the exact values. Each action runs once."""

import logging
from collections import defaultdict
from time import time
from uuid import uuid4

from sqlalchemy import select, update

from open_webui.internal.db import get_async_db
from open_webui.models.wilo import WiloAction
from open_webui.utils.erp_mcp import ERPWriteRefused, call_approved_write

log = logging.getLogger(__name__)

_SHOWN = 10
_SHOWN_SECONDS = 14 * 86400
_TITLES = {
    'customer_edit': 'Ubah data customer {customer}',
    'task_create': 'Buat tugas {name}',
    'task_reassign': 'Alihkan tugas {task} ke {assignee}',
    'task_close': 'Tutup tugas {task}',
    'lead_followup_log': 'Catat follow-up {lead}',
    'revision_draft': 'Buat draf revisi harga {customer}, {items} item',
}


def action_title(tool: str, arguments: dict) -> str:
    """What someone is about to approve, in a few words. ERP refuses it when a name does not belong to its ID."""
    names = defaultdict(str, {key: ' '.join(value.split()) for key, value in arguments.items()})
    names['items'] = str(len(arguments.get('items', '').splitlines()))
    if tool == 'task_reassign' and not names['assignee']:
        return f'Lepas PIC dari tugas {names["task"]}'
    return _TITLES[tool].format_map(names)


async def run_action(user_id: str, client, target: tuple, arguments: dict) -> list[dict]:
    """Do in ERP what this person just approved. When its answer gets lost, the action stays unknown."""
    _, tool, audience, _ = target
    action = WiloAction(
        id=str(uuid4()), user_id=user_id, tool=tool, arguments=arguments, status='unknown', at=int(time())
    )
    async with get_async_db() as db:
        db.add(action)
        await db.commit()
    try:
        result = await call_approved_write(client, audience, tool, arguments, action.id)
    except ERPWriteRefused:
        await _finish(action, 'refused')
        raise
    await _finish(action, 'done')
    return result


async def _finish(action: WiloAction, status: str) -> None:
    from open_webui.utils.wilo_work import _check_by

    try:
        async with get_async_db() as db:
            await db.execute(update(WiloAction).where(WiloAction.id == action.id).values(status=status))
            await db.commit()
        if action.tool.startswith('task_'):
            await _check_by(action.user_id, int(time()))  # Their list of requests may be different now.
    except Exception:
        # ERP already answered, and that answer matters more than this list.
        log.warning('Wilo could not save the result of an action')


async def actions_view(user_id: str) -> list[dict]:
    """What this person let a chat do lately, the newest first."""
    async with get_async_db() as db:
        rows = await db.scalars(
            select(WiloAction)
            .where(WiloAction.user_id == user_id, WiloAction.at > time() - _SHOWN_SECONDS)
            .order_by(WiloAction.at.desc(), WiloAction.id).limit(_SHOWN)
        )
        return [
            {'id': row.id, 'title': action_title(row.tool, row.arguments), 'status': row.status, 'at': row.at}
            for row in rows
        ]
