"""Bridge Wilopo Sites grant events to the employee inbox."""

import asyncio
import json
import logging
import os
import time
from urllib.parse import urlsplit

import aiohttp
import jwt
from fastapi import HTTPException
from open_webui.models.config import Config
from open_webui.models.tools import Tools
from open_webui.utils.inbox import deliver_dataset_events

log = logging.getLogger(__name__)
TOOL_ID = 'wilopo_sites'
# Opt in on the receiving deployment only. A restored database must not drain production events.
PUBLISHER = os.getenv('SITES_INBOX_PUBLISHER_URL', '').strip().rstrip('/')


async def publisher_valves():
    if not PUBLISHER or not await Tools.is_tool_active(TOOL_ID):
        return None
    valves = await Tools.get_tool_valves_by_id(TOOL_ID)
    if not valves or (valves.get('PUBLISHER_URL') or '').rstrip('/') != PUBLISHER:
        return None
    url = urlsplit(PUBLISHER)
    if url.scheme != 'https' or not url.hostname or url.username is not None or url.path or url.query or url.fragment:
        return None
    return valves


def service_headers(valves):
    now = int(time.time())
    token = jwt.encode(
        {'iss': 'open-webui', 'aud': 'wilopo-sites-inbox', 'sub': TOOL_ID, 'iat': now, 'exp': now + 60},
        valves['OPENWEBUI_JWT_SECRET'],
        algorithm='HS256',
    )
    headers = {
        'Authorization': 'Bearer ' + valves['PUBLISHER_TOKEN'],
        'X-Sites-Inbox-Jwt': token,
        'User-Agent': 'WilopoSites/1.0 (+https://ai.wilopocargo.com)',
    }
    if valves.get('CF_ACCESS_CLIENT_ID'):
        headers['CF-Access-Client-Id'] = valves['CF_ACCESS_CLIENT_ID']
        headers['CF-Access-Client-Secret'] = valves['CF_ACCESS_CLIENT_SECRET']
    return headers


async def sync_dataset_events(session):
    if not await Config.get('notifications.enable'):
        return
    valves = await publisher_valves()
    if not valves:
        return
    url = PUBLISHER + '/internal/dataset-events'
    async with session.get(url, headers=service_headers(valves), allow_redirects=False) as response:
        if response.status != 200:
            raise RuntimeError('Sites event fetch failed')
        events = (await response.json())['events']
    if not events:
        return
    # Commit before acknowledging. A lost acknowledgement replays the same inbox event keys.
    revisions = await deliver_dataset_events(events)
    if revisions:
        async with session.post(
            url + '/ack', headers=service_headers(valves), json={'revisions': revisions}, allow_redirects=False
        ) as response:
            if response.status != 200 or (await response.json()).get('ok') is not True:
                raise RuntimeError('Sites event acknowledgement failed')


async def sites_inbox_loop():
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15), cookie_jar=aiohttp.DummyCookieJar()
    ) as session:
        while True:
            try:
                await sync_dataset_events(session)
            except Exception as exc:
                # Do not log payloads, employee addresses or signed headers.
                log.warning('Sites inbox delivery failed (%s); retrying next poll', type(exc).__name__)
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
