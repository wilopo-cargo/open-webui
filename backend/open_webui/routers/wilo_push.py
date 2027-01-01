"""Manage this native session's notifications without identifying other devices."""

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from open_webui.models.wilo_push import push_destination, push_registration, register_push, unregister_push
from open_webui.routers.mfa import MfaRoute
from open_webui.utils.auth import bearer_security, get_human_user
from open_webui.utils.wilo_access import WiloAccess, require_wilo
from open_webui.utils.wilo_push import push_available
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.exc import IntegrityError

# Use the same private validation and no-store responses as the native session routes.
router = APIRouter(route_class=MfaRoute)


class Registration(BaseModel):
    model_config = ConfigDict(extra='forbid')

    token: SecretStr = Field(min_length=20, max_length=4096)
    binding_token: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')


def _native_claims(request: Request, bearer: HTTPAuthorizationCredentials | None, user_id: str) -> dict:
    claims = getattr(request.state, 'claims', None) or {}
    if (
        bearer is None or getattr(request.state, 'auth_type', None) != 'jwt' or claims.get('typ') != 'session'
        or claims.get('id') != user_id or not claims.get('sid')
    ):
        raise HTTPException(403, 'Sesi aplikasi Wilo diperlukan.')
    return claims


def _view(binding_token: str | None, needs_token: bool = False) -> dict:
    return {'available': push_available(), 'binding_token': binding_token, 'needs_token': needs_token}


@router.get('/wilo/push')
async def get_push(
    request: Request,
    access: WiloAccess = Depends(require_wilo),
    bearer: HTTPAuthorizationCredentials | None = Depends(bearer_security),
):
    claims = _native_claims(request, bearer, access.user.id)
    return _view(*(await push_registration(access.user.id, claims['sid'])))


class NotificationTap(BaseModel, extra='forbid'):
    occurrence: str = Field(pattern=r'^[0-9a-f]{32}$')
    binding_token: str = Field(pattern=r'^[0-9a-f]{32}$')


@router.post('/wilo/push/open')
async def open_push(
    form: NotificationTap,
    request: Request,
    access: WiloAccess = Depends(require_wilo),
    bearer: HTTPAuthorizationCredentials | None = Depends(bearer_security),
):
    """Return a locator, never a snapshot of the message or permission to act on it."""
    claims = _native_claims(request, bearer, access.user.id)
    target = await push_destination(access.user.id, claims['sid'], form.binding_token, form.occurrence)
    if not target:
        raise HTTPException(404, 'Notifikasi sudah tidak tersedia.')
    return target


@router.put('/wilo/push')
async def set_push(
    form: Registration,
    request: Request,
    access: WiloAccess = Depends(require_wilo),
    bearer: HTTPAuthorizationCredentials | None = Depends(bearer_security),
):
    claims = _native_claims(request, bearer, access.user.id)
    if not push_available():
        raise HTTPException(503, 'Notifikasi belum tersedia.')
    token = form.token.get_secret_value()
    if not re.fullmatch(r'[A-Za-z0-9:_-]+', token):
        raise HTTPException(422, 'Token notifikasi tidak valid.')
    try:
        binding = await register_push(access.user.id, claims['sid'], claims.get('session_stamp'), token, form.binding_token)
    except IntegrityError:
        raise HTTPException(409, 'Token notifikasi sudah terdaftar.') from None
    return _view(binding)


@router.delete('/wilo/push')
async def delete_push(
    request: Request,
    user=Depends(get_human_user),
    bearer: HTTPAuthorizationCredentials | None = Depends(bearer_security),
):
    # Opting out and signing out must work even if Wilo access was removed or FCM was turned off.
    claims = _native_claims(request, bearer, user.id)
    await unregister_push(user.id, claims['sid'])
    return _view(None)
