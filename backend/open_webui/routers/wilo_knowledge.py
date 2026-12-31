"""Company Brain source setup, owner review, history, and current-only search."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from open_webui.utils import wilo_knowledge as knowledge
from open_webui.utils.wilo_access import WiloAccess, require_wilo
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(prefix='/wilo/knowledge')


class SourceForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    collection_id: str = Field(min_length=1, max_length=200)


class ReviewForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: Literal['approve', 'reject', 'retire']
    replace_revision_id: str | None = Field(default=None, min_length=1, max_length=200)
    reason: str | None = Field(default=None, max_length=1000)


@router.get('/sources')
async def get_sources(access: WiloAccess = Depends(require_wilo)):
    return await knowledge.list_sources(access.user.id)


@router.post('/sources')
async def post_source(form: SourceForm, access: WiloAccess = Depends(require_wilo)):
    return await knowledge.bind_source(access.user.id, form.collection_id)


@router.delete('/sources/{collection_id}')
async def delete_source(collection_id: str, access: WiloAccess = Depends(require_wilo)):
    return await knowledge.unbind_source(access.user.id, collection_id)


@router.get('/review')
async def get_reviews(
    status: Literal['pending', 'history'] = 'pending',
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
    access: WiloAccess = Depends(require_wilo),
):
    return await knowledge.review_list(access.user.id, status, limit, offset)


@router.get('/review/{revision_id}')
async def get_review(revision_id: str, access: WiloAccess = Depends(require_wilo)):
    return await knowledge.review_detail(access.user.id, revision_id)


@router.post('/review/{revision_id}')
async def post_review(revision_id: str, form: ReviewForm, access: WiloAccess = Depends(require_wilo)):
    if form.replace_revision_id and form.decision != 'approve':
        raise HTTPException(422, 'Versi pengganti hanya dapat dipilih saat menyetujui revisi.')
    return await knowledge.decide_revision(
        access.user.id, revision_id, form.decision, form.replace_revision_id, (form.reason or '').strip() or None
    )


@router.get('/search')
async def search(q: str = Query(min_length=1, max_length=500), access: WiloAccess = Depends(require_wilo)):
    return {'items': await knowledge.search(access.user.id, q)}
