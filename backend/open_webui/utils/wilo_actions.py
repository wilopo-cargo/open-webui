"""What people let a chat do in V3, after they approved the exact values. Each action runs once.

After they approved the same kind of action a few times, they can let Wilo do it without asking. That is a rule.
"""

import logging
import re
from collections import defaultdict
from datetime import datetime
from time import time
from typing import Literal
from uuid import uuid4

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError

from open_webui.internal.db import get_async_db
from open_webui.models.chats import _wilo_chat_id
from open_webui.models.config import Config
from open_webui.models.wilo import WiloAction, WiloRule
from open_webui.utils.erp_mcp import ERP_RULE_ALLOWED_META, ERPWriteRefused, call_approved_write
from open_webui.utils.misc import get_content_from_message

log = logging.getLogger(__name__)

RULES_KEY = 'wilo.rules'
RuleTool = Literal['task_close', 'lead_followup_log']
RULE_TITLES: dict[RuleTool, str] = {'task_close': 'Tutup tugas', 'lead_followup_log': 'Catat follow-up lead'}
_RULE_NAMES: dict[str, str] = {'task_close': 'task', 'lead_followup_log': 'lead'}  # The value that names the record.
_WORD = re.compile(r'\w(?:[\w/.-]*\w)?')  # A code such as 102/WC-A stays in one piece.
_ENOUGH = 3  # Approvals before someone can skip the question.
_BRIEF_LINES = 5
_OUTCOMES = {'done': 'selesai', 'refused': 'ditolak V3', 'unknown': 'belum pasti, cek di V3'}
_SHOWN = 10
_SHOWN_SECONDS = 14 * 86400
_TITLES = {
    'customer_edit': 'Ubah data customer {customer}',
    'task_create': 'Buat tugas {name}',
    'task_reassign': 'Alihkan tugas {task} ke {assignee}',
    'task_close': 'Tutup tugas {task}',
    'lead_followup_log': 'Catat follow-up {lead}',
    'revision_draft': 'Buat draf revisi harga {customer}, {items} item',
    'special_price_set': 'Ubah {prices} harga khusus {customer} di {warehouse}',
}


def action_title(tool: str, arguments: dict) -> str:
    """What someone is about to approve, in a few words. ERP refuses it when a name does not belong to its ID."""
    names = defaultdict(str, {key: ' '.join(value.split()) for key, value in arguments.items()})
    for lines in ('items', 'prices'):
        names[lines] = str(len(arguments.get(lines, '').splitlines()))
    if tool == 'task_reassign' and not names['assignee']:
        return f'Lepas PIC dari tugas {names["task"]}'
    if tool == 'special_price_set' and names['group']:
        names['customer'] = names['group']  # The prices count for every customer in it. V3's names start with GRUP.
    return _TITLES[tool].format_map(names)


async def run_action(
    user_id: str, client, target: tuple, arguments: dict, call: str, rule: WiloRule | None = None
) -> list[dict]:
    """Do in ERP what this person approved, just now or with a rule. When its answer gets lost, it stays unknown.

    Each call runs once. A tab that was left open can write an old state of the chat back, and show its card again.
    """
    _, tool, audience, _ = target
    action = WiloAction(
        id=str(uuid4()), user_id=user_id, tool=tool, arguments=arguments, status='unknown', at=int(time()),
        rule_id=rule and rule.id, call=call,
    )
    proof = rule and {'id': rule.id, 'daily_max': str(rule.daily_max), 'until': rule.until}
    async with get_async_db() as db:
        db.add(action)
        try:
            await db.commit()
        except IntegrityError:
            raise ERPWriteRefused('This was already answered once. What became of it is in Aktivitas.') from None
    try:
        result = await call_approved_write(client, audience, tool, arguments, action.id, proof)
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
            {
                'id': row.id, 'title': action_title(row.tool, row.arguments), 'status': row.status, 'at': row.at,
                'asked': row.rule_id is None,
            }
            for row in rows
        ]


def _today() -> datetime:
    from open_webui.utils.wilo import WIB

    return datetime.now(WIB).replace(hour=0, minute=0, second=0, microsecond=0)


async def _used(db, rule: WiloRule) -> int:
    """How often it was used today."""
    return await db.scalar(select(func.count()).where(
        WiloAction.rule_id == rule.id, WiloAction.status != 'refused', WiloAction.at >= _today().timestamp()
    ))


def _names_it(said: str, name: str) -> bool:
    """Whether someone's own words name this record: with a whole code from its name, or else with half of its words."""
    said, words = ({word for word in _WORD.findall(text.casefold()) if len(word) > 2} for text in (said, name))
    codes = {word for word in words if any(map(str.isdigit, word))}
    return bool(said & codes) if codes else 0 < len(words) <= 2 * len(said & words)


async def usable_rule(metadata: dict, tool: str, definition: dict, arguments: dict) -> WiloRule | None:
    """This person's rule, if it covers this one and still allows one more today.

    Only when they ask for it themselves in Wilo's chat, and name the record. Otherwise text that the AI reads, such as
    the notes of a task, could make it do this while they asked for something else.
    """
    user_id = metadata.get('user_id')
    if (
        not metadata.get('human') or metadata.get('chat_id') != _wilo_chat_id(user_id)
        or (definition.get('_meta') or {}).get(ERP_RULE_ALLOWED_META) is not True or not await Config.get(RULES_KEY)
        or not _names_it(
            get_content_from_message(metadata.get('user_message') or {}) or '', arguments.get(_RULE_NAMES.get(tool), '')
        )
    ):
        return None
    async with get_async_db() as db:
        rule = await db.scalar(select(WiloRule).where(
            WiloRule.user_id == user_id, WiloRule.tool == tool, WiloRule.until >= _today().date().isoformat()
        ))
        # After an unknown outcome someone has to look first. Doing it again could do it twice.
        unsure = await db.scalar(select(exists().where(
            WiloAction.user_id == user_id, WiloAction.tool == tool, WiloAction.status == 'unknown',
            WiloAction.at >= _today().timestamp(),
        )))
        return rule if rule and not unsure and await _used(db, rule) < rule.daily_max else None


async def _approved(db, user_id: str) -> dict[str, int]:
    """How often this person approved each kind of action themselves, and V3 did it."""
    return dict((await db.execute(
        select(WiloAction.tool, func.count())
        .where(WiloAction.user_id == user_id, WiloAction.rule_id.is_(None), WiloAction.status == 'done')
        .group_by(WiloAction.tool)
    )).all())


async def rules_view(user_id: str) -> dict | None:
    """The rules this person has, and the ones they can make by now. None while switched off."""
    if not await Config.get(RULES_KEY):
        return None
    async with get_async_db() as db:
        rules = {
            rule.tool: {
                'tool': rule.tool, 'title': RULE_TITLES[rule.tool], 'daily_max': rule.daily_max, 'until': rule.until,
                'used': await _used(db, rule),
            }
            for rule in await db.scalars(select(WiloRule).where(
                WiloRule.user_id == user_id, WiloRule.until >= _today().date().isoformat()
            ).order_by(WiloRule.tool))
        }
        approved = await _approved(db, user_id)
    return {
        'rules': list(rules.values()),
        'offers': [
            {'tool': tool, 'title': title, 'times': approved[tool]}
            for tool, title in RULE_TITLES.items() if tool not in rules and approved.get(tool, 0) >= _ENOUGH
        ],
    }


async def set_rule(user_id: str, tool: RuleTool, daily_max: int | None, days: int) -> bool:
    """Make or replace a rule, or stop it without a daily maximum. False when they did not approve it often enough."""
    from open_webui.utils.wilo_targets import DAY

    async with get_async_db() as db:
        if daily_max and (not await Config.get(RULES_KEY, db=db) or (await _approved(db, user_id)).get(tool, 0) < _ENOUGH):
            return False
        await db.execute(delete(WiloRule).where(WiloRule.user_id == user_id, WiloRule.tool == tool))
        if daily_max:
            until = (_today().date() + days * DAY).isoformat()
            db.add(WiloRule(id=str(uuid4()), user_id=user_id, tool=tool, daily_max=daily_max, until=until))
        await db.commit()
    return True


async def brief_actions(user_id: str, now: datetime, activity: dict) -> str | None:
    """What Wilo did without asking since the brief before."""
    from open_webui.utils.wilo import literal_text

    since = activity.get('actions_at') or now.timestamp() - 86400
    activity['actions_at'] = int(now.timestamp())
    async with get_async_db() as db:
        rows = list(await db.scalars(
            select(WiloAction)
            .where(WiloAction.user_id == user_id, WiloAction.rule_id.is_not(None), WiloAction.at >= since)
            .order_by(WiloAction.at, WiloAction.id)
        ))
    if not rows:
        return None
    lines = [
        f'- {literal_text(action_title(row.tool, row.arguments))}, {_OUTCOMES[row.status]}' for row in rows[:_BRIEF_LINES]
    ]
    if len(rows) > _BRIEF_LINES:
        lines.append(f'- {len(rows) - _BRIEF_LINES} lainnya di Aktivitas')
    return f'Yang sudah saya kerjakan di V3 tanpa tanya dulu ({len(rows)}):\n\n' + '\n'.join(lines)
