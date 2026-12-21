"""Bridge the Wilopo Sites catalog and grant events to Open WebUI."""

import asyncio
import json
import logging
import os
import re
import time
from typing import Annotated, Literal
from urllib.parse import urlsplit

import aiohttp
import jwt
from fastapi import Depends, HTTPException
from open_webui.env import ENABLE_TOOLS
from open_webui.internal.db import get_async_db_context
from open_webui.models.config import Config
from open_webui.models.notifications import AppAccessSlug, AppAccessTitle, DatasetEmail, DatasetRevision
from open_webui.models.tools import Tools
from open_webui.models.users import User, UserModel, Users
from open_webui.utils.auth import get_human_user
from open_webui.utils.inbox import deliver_app_access_events, deliver_dataset_events
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from typing_extensions import TypedDict

log = logging.getLogger(__name__)
TOOL_ID = 'wilopo_sites'
# Opt in on the receiving deployment only. A restored database must not drain production events.
PUBLISHER = os.getenv('SITES_INBOX_PUBLISHER_URL', '').strip().rstrip('/')

_EMPLOYEE_EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@wilopocargo\.id")
_APP_PATH = re.compile(r'/v1/catalog/[a-f0-9-]{36}/(open|details|request|visibility|members)')
_MEMBER_EMAIL = re.compile(r"^[a-z0-9.!#$%&'+/=?^_`{|}~-]+@wilopocargo\.id\Z")
MemberEmail = Annotated[str, Field(max_length=254, pattern=_MEMBER_EMAIL)]


class _CatalogItem(TypedDict):
    id: DatasetRevision
    title: AppAccessTitle


class _OwnedCatalogItem(_CatalogItem):
    hidden: bool


class _CatalogPage(TypedDict):
    items: Annotated[list[_CatalogItem], Field(max_length=100)]
    next: DatasetRevision | None


class _OwnedCatalogPage(TypedDict):
    items: Annotated[list[_OwnedCatalogItem], Field(max_length=100)]
    next: DatasetRevision | None


class _Grant(TypedDict):
    role: Literal['owner', 'editor', 'viewer']
    url: str


class _BatchItem(_Grant):
    id: DatasetRevision


class _Batch(TypedDict):
    items: Annotated[list[_BatchItem], Field(max_length=25)]


class _Allowed(_Grant):
    status: Literal['allowed']
    owner: DatasetEmail
    pending_role: Literal['editor'] | None


class _NotOpen(TypedDict):
    status: Literal['restricted']


class _Pending(TypedDict):
    status: Literal['pending']
    pending_role: Literal['viewer', 'editor']


class _Member(TypedDict):
    email: MemberEmail
    role: Literal['viewer', 'editor', 'revoked']


class _Members(TypedDict):
    owner: DatasetEmail
    company_wide: bool
    members: list[_Member]


class _Updated(TypedDict):
    status: Literal['updated']


class _Visibility(TypedDict):
    hidden: bool


class _Decision(TypedDict):
    status: Literal['approved', 'rejected']


_CATALOG_PAGE = TypeAdapter(_CatalogPage)
_OWNED_CATALOG_PAGE = TypeAdapter(_OwnedCatalogPage)
_APP_SLUG = TypeAdapter(AppAccessSlug)
_DECISION = TypeAdapter(_Decision)
_APP_RESPONSES = {
    ('GET', 'open'): TypeAdapter(Annotated[_Allowed | _NotOpen | _Pending, Field(discriminator='status')]),
    ('GET', 'details'): TypeAdapter(_Allowed),
    ('GET', 'members'): TypeAdapter(_Members),
    ('POST', 'members'): TypeAdapter(_Updated),
    ('POST', 'access'): TypeAdapter(_Batch),
    ('POST', 'request'): TypeAdapter(Annotated[_Allowed | _Pending, Field(discriminator='status')]),
    ('POST', 'visibility'): TypeAdapter(_Visibility),
}
_CATALOG_ERRORS = {400: 'invalid_request', 403: 'forbidden', 404: 'app_unavailable', 409: 'catalog_conflict'}


def _employee_email(user: UserModel | None) -> str | None:
    if user is None or user.role not in ('user', 'admin'):
        return None
    email = user.email.strip().lower()
    return email if len(email) <= 254 and _EMPLOYEE_EMAIL.fullmatch(email) else None


def sites_catalog_enabled(user: UserModel | None, notifications_enabled: bool | None) -> bool:
    return bool(PUBLISHER and ENABLE_TOOLS and notifications_enabled and _employee_email(user))


def _catalog_unavailable() -> HTTPException:
    return HTTPException(503, detail='catalog_unavailable')


async def get_sites_employee(user: UserModel = Depends(get_human_user)) -> UserModel:
    email = _employee_email(user)
    if not email:
        raise HTTPException(403, detail='employee_required')
    try:
        current = await Users.get_user_by_id(user.id)
    except (SQLAlchemyError, ValidationError):
        raise _catalog_unavailable() from None
    if current is None or current.role != user.role or _employee_email(current) != email:
        raise HTTPException(403, detail='employee_required')
    return current


def _publisher_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), cookie_jar=aiohttp.DummyCookieJar())


async def publisher_valves():
    if not PUBLISHER or not await Tools.is_tool_active(TOOL_ID):
        return None
    valves = await Tools.get_tool_valves_by_id(TOOL_ID)
    configured_url = (valves or {}).get('PUBLISHER_URL')
    if not isinstance(configured_url, str) or configured_url.rstrip('/') != PUBLISHER:
        return None
    try:
        url = urlsplit(PUBLISHER)
    except ValueError:
        return None
    if url.scheme != 'https' or not url.hostname or url.username is not None or url.path or url.query or url.fragment:
        return None
    return valves


def _publisher_headers(valves):
    token = valves.get('PUBLISHER_TOKEN')
    if not isinstance(token, str) or not token:
        raise ValueError('Missing Sites publisher credential.')
    headers = {
        'Authorization': 'Bearer ' + token,
        'User-Agent': 'WilopoSites/1.0 (+https://ai.wilopocargo.com)',
    }
    client_id = valves.get('CF_ACCESS_CLIENT_ID')
    client_secret = valves.get('CF_ACCESS_CLIENT_SECRET')
    if client_id or client_secret:
        if not isinstance(client_id, str) or not client_id or not isinstance(client_secret, str) or not client_secret:
            raise ValueError('Incomplete Sites Access credentials.')
        headers['CF-Access-Client-Id'] = client_id
        headers['CF-Access-Client-Secret'] = client_secret
    return headers


def service_headers(valves):
    now = int(time.time())
    headers = _publisher_headers(valves)
    headers['X-Sites-Inbox-Jwt'] = jwt.encode(
        {'iss': 'open-webui', 'aud': 'wilopo-sites-inbox', 'sub': TOOL_ID, 'iat': now, 'exp': now + 60},
        valves['OPENWEBUI_JWT_SECRET'],
        algorithm='HS256',
    )
    return headers


async def _catalog_error(response) -> HTTPException:
    detail = _CATALOG_ERRORS.get(response.status)
    if not detail:
        return _catalog_unavailable()
    payload = await response.json()
    error = payload.get('error') if isinstance(payload, dict) else None
    code = error.get('code') if isinstance(error, dict) else None
    if not isinstance(code, str) or code == 'email_not_allowed':
        return _catalog_unavailable()
    if response.status == 409:
        if code in ('viewer_limit', 'editor_limit', 'exclusion_limit'):
            return HTTPException(422, detail=code)
        if code in ('request_stale', 'member_stale'):
            detail = code
    return HTTPException(response.status, detail=detail)


def _catalog_response_model(method, path, params):
    if method == 'GET' and path == '/v1/catalog':
        return _OWNED_CATALOG_PAGE if params and params.get('scope') == 'owned' else _CATALOG_PAGE
    if method == 'POST' and path == '/v1/catalog/decisions':
        return _DECISION
    if path == '/v1/catalog/access':
        return _APP_RESPONSES.get((method, 'access'))
    match = _APP_PATH.fullmatch(path)
    return _APP_RESPONSES.get((method, match[1])) if match else None


async def catalog_call(user: UserModel, method: str, path: str, *, params=None, body=None) -> dict:
    model = _catalog_response_model(method, path, params)
    if model is None:
        raise _catalog_unavailable()
    try:
        if not sites_catalog_enabled(user, await Config.get('notifications.enable')):
            raise _catalog_unavailable()
        valves = await publisher_valves()
        if not valves:
            raise _catalog_unavailable()
        host = urlsplit(PUBLISHER).hostname or ''
        domain = host.removeprefix('publisher.')
        if domain == host or not re.fullmatch(r'[a-z0-9]+(?:[.-][a-z0-9]+)*', domain):
            raise _catalog_unavailable()
        secret = valves.get('OPENWEBUI_JWT_SECRET')
        if not isinstance(secret, str) or len(secret.encode()) < 32:
            raise _catalog_unavailable()
        headers = _publisher_headers(valves)
        now = int(time.time())
        headers['X-OpenWebUI-User-Jwt'] = jwt.encode(
            {'iss': 'open-webui', 'sub': user.id, 'email': user.email.strip().lower(), 'iat': now, 'exp': now + 60},
            secret,
            algorithm='HS256',
        )
        async with _publisher_session() as session:
            async with session.request(
                method, PUBLISHER + path, params=params, json=body, headers=headers, allow_redirects=False
            ) as response:
                if response.status != 200:
                    raise await _catalog_error(response)
                raw = await response.json()
                result = model.validate_python(raw, strict=True)
        if model is _APP_RESPONSES['GET', 'members']:
            if result['owner'] != _employee_email(user):
                raise _catalog_unavailable()
            members = result['members']
            listed = {result['owner']}
            for member in members:
                if member['email'] in listed:
                    raise _catalog_unavailable()
                listed.add(member['email'])
            if result['company_wide']:
                # Sites stores exceptions, not a copy of the employee directory.
                async with get_async_db_context() as db:
                    emails = await db.scalars(select(User.email).where(User.role.in_(['user', 'admin'])))
                    for address in emails:
                        email = address.strip().lower()
                        if email not in listed and len(email) <= 254 and _MEMBER_EMAIL.fullmatch(email):
                            members.append({'email': email, 'role': 'viewer'})
                            listed.add(email)
            return result
        if result.get('status') in ('restricted', 'pending') and ('owner' in raw or 'url' in raw):
            raise _catalog_unavailable()
        if path == '/v1/catalog/access':
            grants = result['items']
            remaining = set(body['ids'])
            for item in grants:
                if item['id'] not in remaining:
                    raise _catalog_unavailable()
                remaining.remove(item['id'])
        elif result.get('status') == 'allowed':
            if result['role'] != 'viewer' and result['pending_role'] is not None:
                raise _catalog_unavailable()
            grants = (result,)
        else:
            return result
        for grant in grants:
            url = grant['url']
            prefix, suffix = 'https://', f'.{domain}/'
            if not url.startswith(prefix) or not url.endswith(suffix):
                raise _catalog_unavailable()
            _APP_SLUG.validate_python(url[len(prefix) : -len(suffix)], strict=True)
        return result
    except (aiohttp.ClientError, TimeoutError, ValueError, jwt.PyJWTError, SQLAlchemyError):
        raise _catalog_unavailable() from None


async def _sync_events(session, path, deliver):
    if not await Config.get('notifications.enable'):
        return
    valves = await publisher_valves()
    if not valves:
        return
    url = PUBLISHER + path
    async with session.get(url, headers=service_headers(valves), allow_redirects=False) as response:
        if response.status != 200:
            raise RuntimeError('Sites event fetch failed')
        events = (await response.json())['events']
    if not events:
        return
    # Commit before acknowledging. A lost acknowledgement replays the same inbox event keys.
    revisions = await deliver(events)
    if revisions:
        async with session.post(
            url + '/ack', headers=service_headers(valves), json={'revisions': revisions}, allow_redirects=False
        ) as response:
            if response.status != 200 or (await response.json()).get('ok') is not True:
                raise RuntimeError('Sites event acknowledgement failed')


async def sync_dataset_events(session):
    await _sync_events(session, '/internal/dataset-events', deliver_dataset_events)


async def sync_app_access_events(session):
    await _sync_events(session, '/internal/app-access-events', deliver_app_access_events)


async def sites_inbox_loop():
    feeds = (sync_dataset_events, sync_app_access_events)
    async with _publisher_session() as session:
        while True:
            for sync in feeds:
                try:
                    await sync(session)
                except Exception as exc:
                    # Do not log payloads, employee addresses or signed headers.
                    log.warning(
                        'Sites inbox delivery failed (%s, %s); retrying next poll', sync.__name__, type(exc).__name__
                    )
            await asyncio.sleep(15)


async def decide_dataset(request, user, data: dict, decision: str) -> str:
    from open_webui.utils.tools import get_tools

    if not await publisher_valves():
        raise HTTPException(503, 'Wilopo Sites is unavailable.')
    # Use the installed tool so normal access checks, session identity and signing apply.
    tools = await get_tools(request, [TOOL_ID], user, {'__user__': {'id': user.id, 'email': user.email}})
    method = tools.get('decide_dataset_access')
    if not method:
        raise HTTPException(403, 'You need access to the Wilopo Sites tool.')
    action = {'approve': 'approve', 'reject': 'revoke'}[decision]
    result = json.loads(
        await method['callable'](
            dataset_id=data['dataset_id'],
            slug=data['slug'],
            revision=data['revision'],
            decision=action,
            confirmation=True,
        )
    )
    status = result.get('status')
    if status == 409:
        raise HTTPException(409, 'This request has already changed. Refresh your inbox.')
    if status == 403:
        raise HTTPException(403, 'Only the dataset owner can decide this request.')
    expected = 'active' if action == 'approve' else 'revoked'
    if status != 200 or result['body'].get('state') != expected or result['body'].get('slug') != data['slug']:
        raise HTTPException(502, 'Could not confirm the decision. Refresh your inbox before retrying.')
    return 'approved' if action == 'approve' else 'rejected'
