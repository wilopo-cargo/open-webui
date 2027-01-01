"""Deliver generic native alerts through FCM without sending Wilo content or identity."""

import asyncio
import hashlib
import logging
import os
import re
from functools import partial
from time import time
from typing import Literal, get_args
from uuid import uuid4

import aiohttp
from open_webui.models.wilo_push import claim_push, forget_push_tokens, has_push_targets
from open_webui.utils.session_pool import get_session

log = logging.getLogger(__name__)

_PROJECT_ID = os.getenv('WILO_FCM_PROJECT_ID', '').strip()
_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
_ERROR_TYPE = 'type.googleapis.com/google.firebase.fcm.v1.FcmError'
_TTL = 3600
_Route = Literal['chat', 'threads', 'activity', 'team', 'decisions', 'knowledge']
_ROUTES = get_args(_Route)
_credentials = None
_refresh_lock = asyncio.Lock()


def push_available() -> bool:
    return re.fullmatch(r'[a-z][a-z0-9-]{4,28}[a-z0-9]', _PROJECT_ID) is not None


def _refresh_credentials():
    import google.auth
    import requests
    from google.auth.transport.requests import Request

    global _credentials
    with requests.Session() as session:
        request = partial(Request(session=session), timeout=5)
        if _credentials is None:
            _credentials, _ = google.auth.default(scopes=(_SCOPE,), request=request)
        _credentials.refresh(request)


async def _headers() -> dict[str, str]:
    from google.auth.credentials import TokenState

    async with _refresh_lock:
        if _credentials is None or _credentials.token_state != TokenState.FRESH:
            await asyncio.to_thread(_refresh_credentials)
        headers = {}
        _credentials.apply(headers)
        return headers


async def _send(session, url, headers, token, binding, route, occurrence, expiry) -> bool:
    message = {
        'token': token,
        'notification': {'title': 'Wilo', 'body': 'Buka Wilo untuk melihat pembaruan.'},
        'data': {'route': route, 'binding_token': binding, 'occurrence': occurrence},
        'android': {'priority': 'HIGH', 'ttl': f'{_TTL}s', 'notification': {'tag': occurrence, 'visibility': 'PRIVATE'}},
        'apns': {
            'headers': {
                'apns-push-type': 'alert', 'apns-priority': '10', 'apns-expiration': expiry,
                'apns-collapse-id': occurrence,
            },
            'payload': {'aps': {'sound': 'default'}},
        },
    }
    async with session.post(
        url, headers=headers, json={'message': message}, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=8),
    ) as response:
        if 200 <= response.status < 300:
            return False
        # Only token-specific errors should remove a token. A project or APNs credential failure is not one.
        terminal = {400: 'INVALID_ARGUMENT', 403: 'SENDER_ID_MISMATCH', 404: 'UNREGISTERED'}.get(response.status)
        if terminal:
            try:
                error = (await response.json()).get('error', {})
                if any(detail.get('@type') == _ERROR_TYPE and detail.get('errorCode') == terminal
                       for detail in error.get('details', ())):
                    return True
            except (aiohttp.ContentTypeError, ValueError):
                pass
        log.warning('Wilo native push refused by FCM: HTTP %d', response.status)
        return False


async def notify_live_decision(user_id: str, chat_id: str, message_id: str, interaction_id: str) -> None:
    """The socket owns this prompt. A tap can reopen its chat, never answer on the employee's behalf."""
    from open_webui.models.chats import _wilo_chat_id

    if not push_available() or chat_id != _wilo_chat_id(user_id):
        return
    # A prompt answered in the open chat needs no notification.
    await asyncio.sleep(5)
    await send_native_push(
        user_id, f'wilo.prompt:{interaction_id}', route='decisions',
        target={'kind': 'message', 'id': message_id},
    )


async def send_native_push(user_id: str, event_key: str, route: _Route = 'chat', *, target: dict | None = None) -> None:
    """Call after committing the event. Use the same key if the same occurrence can run again."""
    if not push_available() or route not in _ROUTES or not event_key:
        return
    try:
        if not await has_push_targets(user_id):
            return
        headers = await _headers()
        session = await get_session()
        occurrence = uuid4().hex
        targets = await claim_push(user_id, hashlib.sha256(event_key.encode()).hexdigest(), occurrence, target)
        if not targets:
            return
        url = f'https://fcm.googleapis.com/v1/projects/{_PROJECT_ID}/messages:send'
        expiry = str(int(time()) + _TTL)
        results = await asyncio.gather(*(
            _send(session, url, headers, token, binding, route, occurrence, expiry) for token, binding in targets
        ), return_exceptions=True)
        gone = []
        for (_, binding), result in zip(targets, results):
            if result is True:
                gone.append(binding)
            elif isinstance(result, Exception):
                log.warning('Wilo native push could not reach FCM: %s', type(result).__name__)
        await forget_push_tokens(gone)
    except Exception as error:
        # The message is already in Wilo. Do not turn a delivery failure into an event failure.
        log.warning('Wilo native push failed: %s', type(error).__name__)
