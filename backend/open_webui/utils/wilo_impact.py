"""Measure only work people report. Leaders see non-overlapping groups, never individual records."""

from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from open_webui.internal.db import get_async_db
from open_webui.models.chat_messages import ChatMessage
from open_webui.models.chats import WILO_MODEL_ID, Chat, _wilo_chat_id, is_owner_wilo_chat, is_wilo_thread
from open_webui.models.users import User
from open_webui.models.wilo import WiloTip
from open_webui.models.wilo_impact import WiloImpactFeedback as Feedback
from open_webui.utils.auth import VERIFIED_USER_ROLES
from open_webui.utils.misc import calculate_sha256_string
from open_webui.utils.session_records import has_pending_tool_approval
from open_webui.utils.wilo_targets import Company, load_company
from open_webui.utils.wilo_threads import _answer
from open_webui.utils.wilo_tips import Shelf
from open_webui.utils.wilo_tips import _load as load_shelf
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

RETENTION_DAYS = 90
MIN_RESPONDENTS = 5
MAX_MINUTES = 7 * 24 * 60
_DAY = 86400
_NOTICE = (
    'Catatan ini sukarela. Pimpinan hanya melihat ringkasan tim tanpa nama setelah cukup banyak orang mengisi. '
    'Isi chat tidak ikut dibagikan. Kamu bisa mengubah atau menarik catatanmu di Dampak Wilo.'
)
_EMPTY = {'without_minutes': None, 'with_minutes': None, 'verification_minutes': None, 'outcome': None}


@dataclass(frozen=True)
class Source:
    kind: Literal['time', 'tip']
    id: str
    key: str
    chat_id: str | None = None
    tip_version: str | None = None


def _missing():
    return HTTPException(404, 'Catatan atau sumbernya tidak tersedia.', headers={'Cache-Control': 'no-store'})


def _changed():
    return HTTPException(
        409, 'Data sudah berubah. Muat ulang sebelum melanjutkan.', headers={'Cache-Control': 'no-store'}
    )


def _owns_chat(row, user_id: str) -> bool:
    return is_owner_wilo_chat(row, user_id) or (
        is_wilo_thread(row, user_id)
        and row.meta.get('wilo_private') is True
        and row.meta.get('parent_chat_id') == _wilo_chat_id(user_id)
    )


def _time_source(chat_id: str, message_id: str, parent_id: str | None) -> Source:
    # Retrying a reply to the same turn does not create another measurement.
    key = f'{len(chat_id)}:{chat_id}:{parent_id or message_id}'
    return Source('time', message_id, key, chat_id=chat_id)


async def message_source(db: AsyncSession, user_id: str, chat_id: str, message_id: str) -> Source:
    row = (await db.execute(
        select(Chat.id, Chat.user_id, Chat.meta, ChatMessage.parent_id, ChatMessage.content, ChatMessage.output,
               ChatMessage.error)
        .join(ChatMessage, ChatMessage.chat_id == Chat.id)
        .where(Chat.id == chat_id, Chat.user_id == user_id, ChatMessage.id == f'{chat_id}-{message_id}',
               ChatMessage.user_id == user_id, ChatMessage.role == 'assistant', ChatMessage.model_id == WILO_MODEL_ID,
               ChatMessage.done.is_(True))
    )).one_or_none()
    if (
        not row or not _owns_chat(row, user_id) or row.error is not None or has_pending_tool_approval(row.output)
        or not _answer({'content': row.content, 'output': row.output}).strip()
    ):
        raise _missing()
    return _time_source(chat_id, message_id, row.parent_id)


def _may_use_tip(shelf: Shelf | None, user_id: str, tip: WiloTip | None) -> bool:
    return bool(
        shelf and tip and tip.shared_at is not None and tip.team_id is not None and tip.author_id != user_id
        and shelf.reads(user_id, tip.team_id)
    )


def _tip_version(tip: WiloTip) -> str:
    # shared_at has second precision. Two edits in that second are still different solutions.
    return calculate_sha256_string(f'{tip.shared_at}:{tip.author_id}:{tip.text}')


async def tip_source(
    db: AsyncSession, user_id: str, tip_id: str, shared_at: int | None = None,
) -> tuple[Source, Company]:
    shelf = await load_shelf(db)
    tip = await db.get(WiloTip, tip_id) if shelf else None
    if not _may_use_tip(shelf, user_id, tip):
        raise _missing()
    if shared_at is not None and shared_at != tip.shared_at:
        raise _changed()
    return Source('tip', tip.id, tip.id, tip_version=_tip_version(tip)), shelf.company


def _team(company: Company | None, user_id: str) -> tuple[str | None, str | None]:
    if company and (chain := company.chain(company.home(user_id))) and chain[-1] == company.top:
        return chain[0], chain[-2] if len(chain) > 1 else chain[0]
    return None, None


def _cutoff(now: int) -> int:
    return now - RETENTION_DAYS * _DAY


def _new_revision(now: int) -> str:
    # A replay of a first submission cannot recreate the record after its retention period.
    return f'new:{now // _DAY}'


def _active(row: Feedback) -> bool:
    return row.without_minutes is not None or row.outcome is not None


_REPORTED = or_(Feedback.without_minutes.is_not(None), Feedback.outcome.is_not(None))


def _feedback(row: Feedback, editable: bool, tip: WiloTip | None = None) -> dict:
    return {
        'id': row.id, 'revision': row.revision, 'kind': row.kind, 'recorded_at': row.recorded_at, 'editable': editable,
        **({'label': _label(tip)} if tip is not None and editable else {}),
        **({key: getattr(row, key) for key in _EMPTY if key != 'outcome'}
           if row.kind == 'time' else {'outcome': row.outcome}),
    }


async def _for_source(db: AsyncSession, user_id: str, source: Source, now: int) -> Feedback | None:
    return await db.scalar(select(Feedback).where(
        Feedback.user_id == user_id, Feedback.kind == source.kind, Feedback.source_key == source.key,
        Feedback.recorded_at > _cutoff(now),
    ))


async def read_feedback(db: AsyncSession, user_id: str, source: Source) -> dict:
    now = int(time())
    row = await _for_source(db, user_id, source, now)
    revision = row.revision if row else _new_revision(now)
    return {
        'notice': _NOTICE, 'max_minutes': MAX_MINUTES,
        'revision': f'{revision}.{source.tip_version}' if source.tip_version else revision,
        'feedback': _feedback(row, True) if row and row.tip_version == source.tip_version and _active(row) else None,
    }


async def save_feedback(
    db: AsyncSession, user_id: str, source: Source, revision: str, measure: dict, company: Company | None = None,
):
    now = int(time())
    values = {
        **_EMPTY, **measure, 'revision': str(uuid4()), 'source_id': source.id, 'tip_version': source.tip_version,
    }
    if revision == _new_revision(now):
        if company is None:
            company = await load_company(db)
        team_id, division_id = _team(company, user_id)
        created = {
            **values, 'id': str(uuid4()), 'user_id': user_id, 'kind': source.kind, 'source_key': source.key,
            'chat_id': source.chat_id, 'team_id': team_id, 'division_id': division_id, 'recorded_at': now,
        }
        insert = sqlite_insert if db.bind.dialect.name == 'sqlite' else pg_insert
        statement = insert(Feedback).values(**created).on_conflict_do_update(
            index_elements=[Feedback.user_id, Feedback.kind, Feedback.source_key], set_=created,
            where=Feedback.recorded_at <= _cutoff(now),
        )
    else:
        statement = update(Feedback).where(
            Feedback.user_id == user_id, Feedback.kind == source.kind, Feedback.source_key == source.key,
            Feedback.revision == revision, Feedback.recorded_at > _cutoff(now),
        ).values(**values)
    if not (await db.execute(statement)).rowcount:
        current = await _for_source(db, user_id, source, now)
        if not current or current.tip_version != source.tip_version or any(
            getattr(current, key) != value for key, value in measure.items()
        ):
            raise _changed()
    await db.commit()


async def save_tip_feedback(db: AsyncSession, user_id: str, source: Source, token: str, outcome: str, company: Company):
    revision, _, tip_version = token.partition('.')
    if tip_version != source.tip_version:
        raise _changed()
    await save_feedback(db, user_id, source, revision, {'outcome': outcome}, company)


async def edit_feedback(db: AsyncSession, user_id: str, feedback_id: str, kind: str, revision: str, measure: dict):
    row = await db.scalar(select(Feedback).where(
        Feedback.id == feedback_id, Feedback.user_id == user_id, Feedback.kind == kind,
        Feedback.recorded_at > _cutoff(int(time())),
    ))
    if not row or not _active(row):
        raise _missing()
    if kind == 'time':
        source = await message_source(db, user_id, row.chat_id, row.source_id)
        if source.key != row.source_key:
            raise _changed()
    else:
        source, _ = await tip_source(db, user_id, row.source_id)
        if source.tip_version != row.tip_version:
            raise _changed()
    await save_feedback(db, user_id, source, revision, measure)


async def withdraw_feedback(db: AsyncSession, user_id: str, feedback_id: str, revision: str):
    # Drop all measurement values. Keep the revision and scope until expiry so a stale write cannot restore them.
    active = (
        Feedback.user_id == user_id, Feedback.id == feedback_id,
        Feedback.recorded_at > _cutoff(int(time())), _REPORTED,
    )
    changed = await db.execute(
        update(Feedback).where(*active, Feedback.revision == revision).values(**_EMPTY, revision=str(uuid4()))
    )
    if not changed.rowcount and await db.scalar(select(Feedback.id).where(*active)):
        raise _changed()
    await db.commit()


def _time_stats(rows: list[Feedback]) -> dict:
    without = with_wilo = verification = 0
    for row in rows:
        without += row.without_minutes
        with_wilo += row.with_minutes
        verification += row.verification_minutes
    return {
        'responses': len(rows), 'without_minutes': without, 'with_minutes': with_wilo,
        'verification_minutes': verification, 'net_minutes': without - with_wilo - verification,
    }


def _tip_stats(rows: list[Feedback]) -> dict:
    worked = sum(row.outcome == 'worked' for row in rows)
    return {'attempts': len(rows), 'worked': worked, 'did_not_work': len(rows) - worked}


def _enough(rows, viewer: str) -> bool:
    # A leader who also answered already knows their own answer. Require five other people.
    return len({row.user_id for row in rows if row.user_id != viewer}) >= MIN_RESPONDENTS


def _label(tip: WiloTip) -> str:
    # This is already shared tip text, not the private source conversation or an author name.
    return ' '.join(tip.text[:120].split()) + ('…' if len(tip.text) > 120 else '')


def _team_view(team, times, reuse, tips, viewer):
    shown, withheld_people = [], set()
    for tip_id, rows in sorted(reuse.items()):
        if _enough(rows, viewer):
            shown.append({'tip_id': tip_id, 'label': _label(tips[tip_id]), **_tip_stats(rows)})
        else:
            withheld_people.update(row.user_id for row in rows if row.user_id != viewer)
    all_reuse = [row for rows in reuse.values() for row in rows]
    # Otherwise subtracting visible solutions from the total can expose a small cohort.
    publish_total = (not withheld_people and len(shown) == len(reuse)) or len(withheld_people) >= MIN_RESPONDENTS
    return {
        'id': team.id, 'team': team.name, 'time': _time_stats(times) if _enough(times, viewer) else None,
        'reuse': _tip_stats(all_reuse) if publish_total and _enough(all_reuse, viewer) else None,
        'solutions': shown,
    }


async def impact_view(db: AsyncSession, user_id: str) -> dict:
    shelf = await load_shelf(db)
    company = shelf.company if shelf else await load_company(db)
    led = [team for team in company.order() if company.leads(user_id, team)] if company else []
    records = (await db.execute(
        select(
            Feedback, Chat.id, Chat.user_id, Chat.meta, ChatMessage.id.label('live_message'),
            ChatMessage.parent_id, ChatMessage.error,
        )
        .join(User, User.id == Feedback.user_id)
        .outerjoin(Chat, and_(Chat.id == Feedback.chat_id, Chat.user_id == Feedback.user_id))
        .outerjoin(ChatMessage, and_(
            ChatMessage.chat_id == Chat.id, ChatMessage.id == Chat.id + '-' + Feedback.source_id,
            ChatMessage.user_id == Feedback.user_id, ChatMessage.role == 'assistant',
            ChatMessage.model_id == WILO_MODEL_ID, ChatMessage.done.is_(True),
        ))
        .where(
            Feedback.recorded_at > _cutoff(int(time())), User.role.in_(VERIFIED_USER_ROLES),
            or_(Feedback.user_id == user_id, Feedback.team_id.in_(led)),
            _REPORTED,
        )
        .order_by(Feedback.recorded_at.desc(), Feedback.id)
    )).all()
    tip_ids = {record[0].source_id for record in records if record[0].kind == 'tip'} if shelf else set()
    tips = {}
    if tip_ids:
        tips = {tip.id: tip for tip in await db.scalars(select(WiloTip).where(WiloTip.id.in_(tip_ids)))}
    versions = {tip_id: _tip_version(tip) for tip_id, tip in tips.items()}
    homes = {}
    personal, personal_time, personal_reuse = [], [], []
    team_times, team_reuse = defaultdict(list), defaultdict(lambda: defaultdict(list))
    led_set = set(led)
    for record in records:
        row = record[0]
        tip = tips.get(row.source_id) if row.kind == 'tip' else None
        visible = (
            _may_use_tip(shelf, row.user_id, tip) and row.tip_version == versions.get(row.source_id)
            if row.kind == 'tip'
            else bool(record.live_message and record.error is None and _owns_chat(record, row.user_id)
                      and _time_source(row.chat_id, row.source_id, record.parent_id).key == row.source_key)
        )
        if row.user_id == user_id:
            personal.append(_feedback(row, visible, tip))
            if visible:
                (personal_time if row.kind == 'time' else personal_reuse).append(row)
        if not visible or row.team_id not in led_set:
            continue
        if row.user_id not in homes:
            homes[row.user_id] = _team(company, row.user_id)
        # Do not roll up across teams, or move a person's historical response with them.
        if homes[row.user_id] != (row.team_id, row.division_id):
            continue
        if row.kind == 'time':
            team_times[row.team_id].append(row)
        elif shelf.reads(user_id, tip.team_id):
            team_reuse[row.team_id][tip.id].append(row)
    return {
        'notice': _NOTICE, 'min_respondents': MIN_RESPONDENTS, 'retention_days': RETENTION_DAYS,
        'max_minutes': MAX_MINUTES,
        'personal': {'time': _time_stats(personal_time), 'reuse': _tip_stats(personal_reuse), 'feedback': personal},
        'teams': [_team_view(company.teams[id], team_times[id], team_reuse[id], tips, user_id) for id in led],
    }


async def _remove(where, db: AsyncSession | None) -> int:
    async with nullcontext(db) if db is not None else get_async_db() as session:
        removed = await session.execute(delete(Feedback).where(where))
        if db is None:
            await session.commit()
        return removed.rowcount


async def cleanup_impact(db: AsyncSession | None = None) -> int:
    """Purge expired measures and withdrawal markers."""
    return await _remove(Feedback.recorded_at <= _cutoff(int(time())), db)


async def erase_impact(user_id: str, db: AsyncSession | None = None) -> int:
    """Erase an account's measurements and withdrawal markers."""
    return await _remove(Feedback.user_id == user_id, db)
