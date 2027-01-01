"""Voluntary Wilo measurements, scoped to the reader's current access."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Response
from open_webui.internal.db import get_async_session
from open_webui.utils import wilo_impact as impact
from open_webui.utils.wilo_access import WiloAccess, require_wilo
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix='/wilo/impact')
Id = Annotated[str, Path(min_length=1, max_length=200)]
Minutes = Annotated[StrictInt, Field(ge=0, le=impact.MAX_MINUTES)]
TipVersion = Annotated[int, Query(ge=0)]
Access = Annotated[WiloAccess, Depends(require_wilo)]
Db = Annotated[AsyncSession, Depends(get_async_session)]


class RevisionForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(min_length=1, max_length=120)


class TimeForm(RevisionForm):
    without_minutes: Minutes
    with_minutes: Minutes
    verification_minutes: Minutes


class TipForm(RevisionForm):
    outcome: Literal['worked', 'did_not_work']


def _values(form: RevisionForm) -> dict:
    return form.model_dump(exclude={'revision'})


@router.get('')
async def get_impact(access: Access, db: Db):
    return await impact.impact_view(db, access.user.id)


@router.get('/messages/{chat_id}/{message_id}')
async def get_message_feedback(chat_id: Id, message_id: Id, access: Access, db: Db):
    source = await impact.message_source(db, access.user.id, chat_id, message_id)
    return await impact.read_feedback(db, access.user.id, source)


@router.put('/messages/{chat_id}/{message_id}', status_code=204, response_class=Response)
async def put_message_feedback(chat_id: Id, message_id: Id, form: TimeForm, access: Access, db: Db):
    source = await impact.message_source(db, access.user.id, chat_id, message_id)
    await impact.save_feedback(db, access.user.id, source, form.revision, _values(form))


@router.get('/tips/{tip_id}')
async def get_tip_feedback(tip_id: Id, shared_at: TipVersion, access: Access, db: Db):
    source, _ = await impact.tip_source(db, access.user.id, tip_id, shared_at)
    return await impact.read_feedback(db, access.user.id, source)


@router.put('/tips/{tip_id}', status_code=204, response_class=Response)
async def put_tip_feedback(tip_id: Id, shared_at: TipVersion, form: TipForm, access: Access, db: Db):
    source, company = await impact.tip_source(db, access.user.id, tip_id, shared_at)
    await impact.save_tip_feedback(db, access.user.id, source, form.revision, form.outcome, company)


@router.put('/feedback/{feedback_id}', status_code=204, response_class=Response)
async def put_feedback(feedback_id: Id, form: TimeForm | TipForm, access: Access, db: Db):
    kind = 'time' if isinstance(form, TimeForm) else 'tip'
    await impact.edit_feedback(db, access.user.id, feedback_id, kind, form.revision, _values(form))


@router.delete('/feedback/{feedback_id}', status_code=204, response_class=Response)
async def delete_feedback(feedback_id: Id, form: RevisionForm, access: Access, db: Db):
    await impact.withdraw_feedback(db, access.user.id, feedback_id, form.revision)
