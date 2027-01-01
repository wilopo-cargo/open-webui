"""Employees review private drafts. Owners receive only questions employees send to them."""

from fastapi import APIRouter, Depends
from open_webui.utils import wilo_signals as signals
from open_webui.utils.wilo_access import WiloAccess, require_wilo
from pydantic import BaseModel, Field, StrictBool, model_validator

router = APIRouter(prefix='/wilo/knowledge/signals')


class Statistics(BaseModel, extra='forbid'):
    enabled: StrictBool


class ShareGap(BaseModel, extra='forbid'):
    collection_id: str = Field(min_length=1, max_length=200)
    owner_id: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=300)
    count: int = Field(strict=True, ge=2)
    consent: StrictBool

    @model_validator(mode='after')
    def consent_required(self):
        if not self.consent:
            raise ValueError('Periksa pertanyaan sebelum mengirim.')
        return self


@router.get('')
async def get_signals(access: WiloAccess = Depends(require_wilo)):
    return await signals.signals_view(access)


@router.put('/statistics')
async def set_statistics(form: Statistics, access: WiloAccess = Depends(require_wilo)):
    return await signals.set_statistics(access.user.id, form.enabled)


@router.delete('/gaps/{gap_id}')
async def dismiss_gap(gap_id: str, access: WiloAccess = Depends(require_wilo)):
    return await signals.handle_gap(access.user.id, gap_id)


@router.post('/gaps/{gap_id}/share')
async def share_gap(gap_id: str, form: ShareGap, access: WiloAccess = Depends(require_wilo)):
    return await signals.handle_gap(access.user.id, gap_id, form)


@router.post('/gaps/{gap_id}/close')
async def close_gap(gap_id: str, access: WiloAccess = Depends(require_wilo)):
    return await signals.close_gap(access.user.id, gap_id)
