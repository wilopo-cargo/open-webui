"""Private Wilo onboarding and morning delivery."""

import asyncio
import logging
import re
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from time import time_ns
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import httpx2
from fastapi import HTTPException
from sqlalchemy import select, text
from open_webui.internal.db import get_async_db
from open_webui.models.chat_messages import ChatMessages
from open_webui.models.chats import WILO_MODEL_ID, Chat, Chats, _wilo_chat_id, is_owner_wilo_chat
from open_webui.runs import has_active_runs

from open_webui.env import ENABLE_TOOL_SERVERS, ERP_MCP_SERVER_ID, ERP_ORIGIN
from open_webui.models.config import Config
from open_webui.utils.access_control import has_connection_access
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.mcp.client import MCPClient
from open_webui.utils.wilo_calls import wilo_call_active

log = logging.getLogger(__name__)
WIB = ZoneInfo('Asia/Jakarta')
NS = 1_000_000_000


def literal_text(text: str) -> str:
    """Someone else's words, shown as typed: no formatting, links, HTML or math."""
    # The chat prints entities as codes and reads \[ \] as math, so square brackets become round ones.
    text = text.translate(str.maketrans('[]', '()'))
    return re.sub(
        r'[\\`*_{}<>#$&:@^|~!=+]|(?<=www)\.', lambda match: f'\\{match[0]}', text, flags=re.IGNORECASE
    )


def wilo_intro(name: str | None, alerts: bool = False) -> str:
    name = literal_text(' '.join((name or '').split())[:80].rstrip())
    greeting = f'Halo {name}' if name else 'Halo'
    daytime = 'Di jam kerja aku juga cek email baru, dan langsung ngabarin kalau ada yang nggak bisa nunggu besok. '
    return (
        f'{greeting}, aku Wilo, asisten kamu di Wilopo. Tiap pagi kerja, aku rangkum yang perlu kamu tahu dari '
        'aplikasi yang terhubung, kayak V3, email, dan kalender, dan dari chat kamu di Open WebUI seminggu terakhir. '
        'Sore hari kerja, aku rangkum yang selesai dan yang masih perlu kamu cek. '
        f'{daytime if alerts else ""}'
        'Kalau mau nanya apa aja, langsung di sini ya.'
    )


OLD_RESULT_CHARS = 400


def forget_old_results(messages: list[dict]) -> None:
    """Take long results out of earlier answers, so Wilo looks things up again instead of repeating old numbers.

    The call stays, with a note as its result, because providers want every call answered. Short results stay too:
    they say what was saved or sent, or name a record. So do hidden ones, which are the app's own notes. Of the lists of
    threads only the latest stays. When that one is outdated too, this turn gets a new list after it.
    """
    lists = [
        item.get('call_id')
        for message in messages if isinstance(message.get('output'), list)
        for item in message['output'] if item.get('hidden') and item.get('name') == 'list_threads'
    ]
    for message in messages:
        output = message.get('output')
        if not isinstance(output, list):
            continue
        looked_up = {
            item.get('call_id'): item.get('ended_at')
            for item in output
            if item.get('type') == 'function_call' and not item.get('hidden')
        }
        message['output'] = [
            {**item, 'output': [{'type': 'input_text', 'text': _old_result(looked_up[item['call_id']])}]}
            if item.get('type') == 'function_call_output'
            and item.get('call_id') in looked_up
            and sum(len(part.get('text') or '') for part in item.get('output') or []) > OLD_RESULT_CHARS
            else item
            for item in output
            if item.get('call_id') not in lists[:-1]
        ]


def _old_result(ended_at: float | None) -> str:
    when = f' from {datetime.fromtimestamp(ended_at, WIB):%Y-%m-%d %H:%M} WIB' if ended_at else ''
    return f'This result{when} is no longer kept. Look it up again if you need it.'


def next_wilo_brief_ns(now_ns: int) -> int:
    now = datetime.fromtimestamp(now_ns // NS, WIB)
    slot = now.replace(hour=7, minute=30, second=0)
    if slot <= now:
        slot += timedelta(days=1)
    if slot.weekday() == 6:
        slot += timedelta(days=1)
    return int(slot.timestamp()) * NS


def brief_state(due):
    return 'new' if due is None else 'enabled' if due > 0 else 'paused'


async def reload_wilo_chat(user_id, chat_id, message_id):
    from open_webui.socket.main import sio

    try:
        await sio.emit(
            'events',
            {'chat_id': chat_id, 'message_id': message_id, 'data': {'type': 'chat:reload'}},
            room=f'user:{user_id}',
        )
    except Exception:
        log.warning('Wilo chat notification failed')


GOOGLE_TOOLS = {
    'gmail': ('https://gmailmcp.googleapis.com/mcp/v1self', 'search_threads', 'gmail.readonly'),
    'googlecalendar': ('https://calendarmcp.googleapis.com/mcp/v1self', 'list_events', 'calendar.events.readonly'),
}
# A sheet is read only for a number target, never for a brief.
_GOOGLE_SERVERS = {
    **GOOGLE_TOOLS,
    'googlesheets': ('https://sheetsmcp.googleapis.com/mcp/v1self', 'get_values', 'spreadsheets.readonly'),
}
READ_EMAIL = 'get_thread'  # The admin can also allow this one for Gmail. Without it Wilo sees only previews.
_GMAIL_APPROVAL_URL = 'https://gmailmcp.googleapis.com/mcp/v1'
_GOOGLE_AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
WILO_AUTH_URLS = {**dict.fromkeys(_GOOGLE_SERVERS, _GOOGLE_AUTH), 'erp': f'{ERP_ORIGIN}/oauth/authorize'}
_SCOPE_PREFIX = 'https://www.googleapis.com/auth/'
_USERINFO = 'https://openidconnect.googleapis.com/v1/userinfo'


def _read_only_scopes(scope, toolkit):
    if not isinstance(scope, str):
        return False
    names = {part.removeprefix(_SCOPE_PREFIX) for part in scope.replace(',', ' ').split()}
    if 'email' in names:
        names.remove('email')
        names.add('userinfo.email')
    return names == {'openid', 'userinfo.email', _GOOGLE_SERVERS[toolkit][2]}


def google_grant_version(token, toolkit):
    """Identify an exact read-only grant without putting its credentials in a preview cache."""
    access, refresh = (token.get(key) for key in ('access_token', 'refresh_token'))
    if (
        isinstance(access, str) and access and isinstance(refresh, str) and refresh
        and _read_only_scopes(token.get('scope'), toolkit)
    ):
        return sha256(JSONCodec.dumps([access, refresh]).encode()).hexdigest()
    return None


def google_grant_owner(email, session_id, token):
    # Access tokens rotate in the same session. A different refresh grant starts a new preview history.
    return sha256(JSONCodec.dumps([email.casefold(), session_id, token['refresh_token']]).encode()).hexdigest()


def allowed_tools(connection) -> set[str]:
    filters = (connection.get('config') or {}).get('function_name_filter_list') or ''
    if isinstance(filters, str):
        filters = [value.strip() for value in filters.split(',') if value.strip()]
    return set(filters)


async def _eligible_servers(user, model, toolkits=GOOGLE_TOOLS):
    tool_ids = ((model.get('info') or {}).get('meta') or {}).get('toolIds')
    if not ENABLE_TOOL_SERVERS or not isinstance(tool_ids, list):
        return {}
    connections = [c for c in (await Config.get('tool_server.connections', []) or []) if c.get('type') == 'mcp']
    id_counts = Counter((c.get('info') or {}).get('id') for c in connections)
    matches = {name: [] for name in toolkits}
    for connection in connections:
        info = connection.get('info') or {}
        config = connection.get('config') or {}
        server_id = info.get('id')
        if (
            not isinstance(server_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', server_id)
            or id_counts[server_id] != 1 or f'server:mcp:{server_id}' not in tool_ids
            or config.get('enable') is not True or connection.get('auth_type') != 'oauth_2.1_static'
        ):
            continue
        scope = info.get('oauth_scope') or config.get('oauth_scope')
        if (
            'erp' in matches
            and server_id == (ERP_MCP_SERVER_ID or 'erp')
            and connection.get('url') == f'{ERP_ORIGIN}/mcp'
            and scope == 'mcp:access'
            and not connection.get('headers')
            and await has_connection_access(user, connection)
        ):
            matches['erp'].append(connection)
        for toolkit, (url, tool, _) in _GOOGLE_SERVERS.items():
            if toolkit not in matches or connection.get('url') != url:
                continue
            extra = {READ_EMAIL} if toolkit == 'gmail' else set()
            if (
                allowed_tools(connection) - extra == {tool} and _read_only_scopes(scope, toolkit)
                and await has_connection_access(user, connection)
            ):
                matches[toolkit].append(connection)
    return {toolkit: eligible[0] for toolkit, eligible in matches.items() if len(eligible) == 1}


async def _wilo_client(request, toolkit, connection):
    client_id = f'mcp:{connection["info"]["id"]}'
    manager = request.app.state.oauth_client_manager
    info = await manager.get_client_info(client_id)
    base = await Config.get('webui.url')
    if not base:
        return None
    base_url = urlsplit(base)
    loopback = base_url.scheme == 'http' and base_url.hostname in ('127.0.0.1', 'localhost', '::1')
    if (
        not base_url.hostname
        or base_url.username is not None
        or re.search(r'[\s\\?#]', base)
        or not (base_url.scheme == 'https' or loopback)
    ):
        return None
    callback = f'{base.rstrip("/")}/oauth/clients/{client_id}/callback'
    metadata = info.server_metadata if info else None
    if (
        not metadata or str(metadata.authorization_endpoint) != WILO_AUTH_URLS[toolkit]
        or not info.redirect_uris or str(info.redirect_uris[0]) != callback
    ):
        return None
    if toolkit == 'erp':
        if (
            str(metadata.issuer).rstrip('/') != ERP_ORIGIN
            or str(metadata.token_endpoint) != f'{ERP_ORIGIN}/oauth/token'
            or info.scope != 'mcp:access' or info.oauth_resource_parameter != 'omit'
        ):
            return None
    elif str(metadata.token_endpoint) != 'https://oauth2.googleapis.com/token' or not _read_only_scopes(info.scope, toolkit):
        return None
    return client_id


async def _resolve_grant(request, user, toolkit, connection):
    from open_webui.models.oauth_sessions import OAuthSessions

    try:
        client_id = await _wilo_client(request, toolkit, connection)
        if not client_id:
            return None
        manager = request.app.state.oauth_client_manager
        token = await manager.get_oauth_token(user.id, client_id)
        if token is None:
            session = await OAuthSessions.get_session_by_provider_and_user_id(client_id, user.id)
            if not session:
                return {'client_id': client_id, 'action': 'connect'}
            if toolkit == 'erp' and not session.token:
                return {'client_id': client_id, 'action': 'reconnect'}
            return {'failed': True}
        action = {'client_id': client_id, 'action': 'reconnect'}
        access = token.get('access_token')
        if not access or not token.get('refresh_token'):
            return action
        if toolkit == 'erp':
            # ERP is for interactive chat only. Never supply its token to a brief.
            return {'client_id': client_id} if token.get('scope', 'mcp:access') == 'mcp:access' else action
        if not _read_only_scopes(token.get('scope'), toolkit):
            return action
        async with httpx.AsyncClient(follow_redirects=False, timeout=8, trust_env=False) as client:
            response = await client.get(_USERINFO, headers={'Authorization': f'Bearer {access}'})
            if response.status_code == 401:
                return action
            response.raise_for_status()
            identity = response.json()
        email = identity.get('email')
        if (
            identity.get('email_verified') is not True
            or not isinstance(email, str)
            or not re.fullmatch(r'[^@\s]+@[^@\s]+', email)
        ):
            return {'failed': True}
        if email.casefold() != user.email.casefold():
            return action
        # Pin the verified token to the current session, not one deleted during the identity check.
        session = await OAuthSessions.get_session_by_provider_and_user_id(client_id, user.id)
        version = google_grant_version(token, toolkit)
        if not session or not version or version != google_grant_version(session.token, toolkit):
            return {'failed': True}
        return {
            'access_token': access, 'client_id': client_id, 'version': version,
            'owner': google_grant_owner(email, session.id, session.token),
        }
    except Exception:
        log.warning('Wilo connection status unavailable: %s', toolkit)
        return {'failed': True}


async def wilo_connections(request, user, model, *, toolkits=GOOGLE_TOOLS, timeout=None) -> dict:
    sources = {}

    async def check(toolkit, connection):
        result = await _resolve_grant(request, user, toolkit, connection)
        if result is not None:
            sources[toolkit] = result

    # One slow refresh must not hide ready actions or block the first Google brief.
    try:
        async with asyncio.timeout(timeout):
            servers = await _eligible_servers(user, model, toolkits)
            await asyncio.gather(*(check(name, server) for name, server in servers.items()))
    except TimeoutError:
        log.warning('Wilo connection status timed out')
    return {name: sources[name] for name in toolkits if name in sources}


def _google_mcp_http_client(headers=None, auth=None):
    async def reject_redirect(response):
        # The MCP SDK can follow same-origin redirects itself.
        if 300 <= response.status_code < 400:
            raise ValueError('Wilo Google MCP redirects are not allowed')

    return httpx2.AsyncClient(
        headers=headers,
        auth=auth,
        verify=True,
        follow_redirects=False,
        trust_env=False,
        timeout=10,
        event_hooks={'response': [reject_redirect]},
    )


async def connect_wilo_gmail_chat(request, user, model, chat_id, connection, event_caller):
    """Use Google's approval endpoint only when the owner searches or reads their email in the chat."""
    fallback_url, tool, _ = GOOGLE_TOOLS['gmail']
    if (
        not event_caller
        or model.get('id') != WILO_MODEL_ID
        or connection.get('url') != fallback_url
        or chat_id != _wilo_chat_id(user.id)
    ):
        return None
    if not is_owner_wilo_chat(await Chats.get_chat_by_id_and_user_id(chat_id, user.id), user.id):
        return None
    gmail = (await _eligible_servers(user, model)).get('gmail')
    if gmail is None or gmail['info']['id'] != (connection.get('info') or {}).get('id'):
        return None

    source = (await _resolve_grant(request, user, 'gmail', gmail)) or {}
    if source.get('action'):
        raise HTTPException(401, 'Connect Gmail with your work account.')
    if 'access_token' not in source:
        raise HTTPException(502, 'Could not verify the Gmail connection.')

    client = MCPClient(event_caller=event_caller, server_name='Gmail')
    try:
        # The SDK handles Google's stateless input requests via the existing elicitation callback;
        # only the user response goes back to Google, never through the model.
        async with asyncio.timeout(15):
            await client.connect(
                _GMAIL_APPROVAL_URL,
                headers={'Authorization': f'Bearer {source["access_token"]}'},
                httpx_client_factory=_google_mcp_http_client,
            )
            specs = [spec for spec in await client.list_tool_specs() if spec['name'] in allowed_tools(gmail)]
        names = [spec['name'] for spec in specs]
        if names.count(tool) != 1 or len(names) != len(set(names)):
            raise HTTPException(502, 'Gmail search is unavailable.')
        client.tool_definitions = {name: client.tool_definitions[name] for name in names}
        return client, specs
    except BaseException:
        await client.disconnect()
        raise


class GoogleAsks(ValueError):
    """Google wants this person's approval first, and nobody is there to give it."""


async def _read(source, toolkit, arguments, *, tool=None, event_caller=None, can_ask=True):
    url, search, _ = _GOOGLE_SERVERS[toolkit]
    interactive = toolkit == 'gmail' and event_caller is not None
    asked = False

    async def nobody_there(_event):
        nonlocal asked
        asked = True
        return {'action': 'cancel'}

    if interactive:
        client = MCPClient(event_caller=event_caller, server_name='Gmail')
    else:
        # Google follows someone's saved "Always allow" for Gmail only for an app that says it can ask them.
        client = MCPClient(event_caller=nobody_there if toolkit == 'gmail' and can_ask else None)
    try:
        async with asyncio.timeout(150 if interactive else 15):
            await client.connect(
                _GMAIL_APPROVAL_URL if interactive else url,
                headers={'Authorization': f'Bearer {source["access_token"]}'},
                httpx_client_factory=_google_mcp_http_client,
            )
            result = await client.call_tool_raw(tool or search, arguments)
        if result.get('isError') or result.get('is_error'):
            raise ValueError
        data = result.get('structuredContent')
        if data is None:
            content = result.get('content')
            if not isinstance(content, list) or len(content) != 1 or content[0].get('type') != 'text':
                raise ValueError
            data = JSONCodec.loads(content[0]['text'])
        if not isinstance(data, dict) or data.get('error'):
            raise ValueError
        return data
    except Exception:
        if not asked:
            # Do not expose the OAuth token, RPC arguments or returned preview data.
            raise ValueError('Wilo Google read failed') from None
    finally:
        await client.disconnect()
    # Nothing saved yet, and nobody is there to ask. A search still gives what needs no approval, one email nothing.
    if tool:
        raise GoogleAsks
    return await _read(source, toolkit, arguments, can_ask=False)


async def interactive_connections(request, user, model, *, toolkit=None):
    try:
        toolkits = (toolkit,) if toolkit else WILO_AUTH_URLS
        return await wilo_connections(request, user, model, toolkits=toolkits, timeout=5)
    except Exception:
        log.warning('Wilo status check failed')
        return {}


async def wilo_actions(request, user, model, *, queue_first: bool):
    sources = await interactive_connections(request, user, model)
    if queue_first and (toolkits := [name for name in GOOGLE_TOOLS if 'access_token' in sources.get(name, {})]):
        await _queue_first_brief(user.id, toolkits)
    if (erp := sources.get('erp')) and 'action' not in erp and 'failed' not in erp:
        from open_webui.utils.wilo_work import check_soon

        await check_soon(user.id)
    # Never send OAuth grant details to the client. An unavailable provider is not a successful connection.
    states = {
        name: 'unavailable' if source.get('failed') else source.get('action', 'connected')
        for name, source in sources.items()
    }
    return [
        {'toolkit': name, 'action': action} for name, action in states.items() if action in ('connect', 'reconnect')
    ], states


async def _queue_first_brief(owner: str, toolkits: list[str]) -> None:
    chat_id = _wilo_chat_id(owner)
    async with Chats._chat_transaction(chat_id) as (_, chat):
        if not is_owner_wilo_chat(chat, owner):
            return
        now_ns = time_ns()
        if (
            not chat.meta.get('wilo_first_brief_pending')
            or 'wilo_first_regular_at' in chat.meta
            or 'wilo_claim_id' in chat.meta
            or (chat.wilo_next_brief_at or 0) <= now_ns
        ):
            return
        # Use the normal worker and lease; restore this exact slot after the one-off run.
        chat.meta = {
            **chat.meta,
            'wilo_first_regular_at': chat.wilo_next_brief_at,
            'wilo_first_toolkits': toolkits,
        }
        chat.wilo_next_brief_at = now_ns
        intro_id = chat.meta.get('wilo_intro_id')
    if intro_id:
        await reload_wilo_chat(owner, chat_id, intro_id)


async def wilo_link(request, user, toolkit, source, chat_id):
    manager = request.app.state.oauth_client_manager
    response = await manager.handle_authorize(request, source['client_id'], user.id, return_to=f'/c/{chat_id}')
    url = response.headers.get('location', '')
    if not url.startswith(WILO_AUTH_URLS[toolkit] + '?') or re.search(r'[\s\\#]', url):
        raise ValueError
    return url


def _window(chat, now):
    if 'wilo_first_regular_at' in chat.meta:
        return 'first'
    return 'morning' if now.weekday() != 6 and (7, 30) <= (now.hour, now.minute) < (12, 0) else None


def _advance(chat, now_ns, *, first_done=False):
    meta = {**(chat.meta or {})}
    regular_slot = meta.pop('wilo_first_regular_at', None)
    meta.pop('wilo_first_toolkits', None)
    meta.pop('wilo_claim_id', None)
    meta.pop('wilo_claim_date', None)
    meta.pop('wilo_claim_window', None)
    if first_done:
        meta.pop('wilo_first_brief_pending', None)
    chat.meta = meta
    chat.wilo_next_brief_at = regular_slot if regular_slot is not None else next_wilo_brief_ns(now_ns)


async def claim_due_wilo_briefs(now_ns: int, limit: int = 10) -> list[tuple[str, str]]:
    now = datetime.fromtimestamp(now_ns // NS, WIB)
    due = Chat.wilo_next_brief_at
    stmt = select(Chat).where(due > 0, due <= now_ns).order_by(due).limit(limit)
    claimed = []
    async with get_async_db() as db:
        if db.bind.dialect.name == 'sqlite':
            if not await db.scalar(stmt.with_only_columns(Chat.id).limit(1)):
                return []
            await db.rollback()
            await db.execute(text('BEGIN IMMEDIATE'))
        else:
            stmt = stmt.with_for_update(skip_locked=True)
        for chat in (await db.scalars(stmt)).all():
            if not is_owner_wilo_chat(chat, chat.user_id) or not (window := _window(chat, now)):
                _advance(chat, now_ns)
                continue
            claim = str(uuid4())
            chat.meta = {
                **chat.meta, 'wilo_claim_id': claim, 'wilo_claim_date': now.date().isoformat(),
                'wilo_claim_window': window,
            }
            chat.wilo_next_brief_at = now_ns + 300 * NS
            claimed.append((chat.id, claim))
        await db.commit()
    return claimed


def _live(chat, owner, claim, now_ns):
    now = datetime.fromtimestamp(now_ns // NS, WIB)
    return (
        is_owner_wilo_chat(chat, owner)
        and chat.meta.get('wilo_claim_id') == claim
        and chat.meta.get('wilo_claim_date') == now.date().isoformat()
        and (chat.wilo_next_brief_at or 0) > now_ns
        and chat.meta.get('wilo_claim_window') is not None
        and chat.meta['wilo_claim_window'] == _window(chat, now)
    )


async def idle_wilo_leaf(db, chat):
    if wilo_call_active(chat) or chat.id in await ChatMessages.get_in_progress_chats([chat.id], db=db):
        return False
    leaf = await Chats.wilo_leaf(db, chat)
    if leaf and (leaf['role'] == 'user' or leaf.get('done') is False):
        return False
    return leaf


async def _owner_model(request, owner):
    from open_webui.models.auths import Auths
    from open_webui.models.users import Users
    from open_webui.utils.auth import VERIFIED_USER_ROLES
    from open_webui.utils.models import get_available_wilo_model

    user = await Users.get_user_by_id(owner)
    if not user or user.role not in VERIFIED_USER_ROLES:
        return None, None
    auth = await Auths.get_auth_by_id(owner)
    if not auth or not auth.active:
        return None, None
    return user, await get_available_wilo_model(request, user)


def reads_chats(model) -> bool:
    """The two switches of the preset that also decide whether Wilo can look up chats in its own chat."""
    meta = (model.get('info') or {}).get('meta') or {}
    return (meta.get('capabilities') or {}).get('builtin_tools', True) and (meta.get('builtinTools') or {}).get('chats', True)


async def execute_wilo_brief(app, chat_id: str, claim_id: str) -> None:
    from open_webui.utils.automations import _build_request
    from open_webui.utils.wilo_sources import mark_told
    from open_webui.utils.wilo_summary import summarize
    from open_webui.utils.wilo_week import week_brief
    from open_webui.utils.wilo_work import brief_requests

    request = _build_request(app)
    if await has_active_runs(app.state.redis, chat_id):
        return
    async with get_async_db() as db:
        chat = await db.get(Chat, chat_id)
        if not chat or not _live(chat, chat.user_id, claim_id, time_ns()):
            return
        owner = chat.user_id
        previous = chat.meta.get('wilo_activity', {})
        activity = deepcopy(previous)
        activity['result'] = 'unavailable'
        first_toolkits = chat.meta.get('wilo_first_toolkits')
        intro_id = chat.meta.get('wilo_intro_id')
        original = await idle_wilo_leaf(db, chat)
        if original is False:
            return
        parent_id = original and original['id']
    defer = False

    async def still_allowed():
        nonlocal defer
        if defer:
            return False
        current, preset = await _owner_model(request, owner)
        if not preset or current.email != user.email or preset.get('info') != model.get('info'):
            return False
        grants = await _eligible_servers(current, preset)
        if grants != initial_grants:
            return False
        # Disconnect or reauthorization supersedes even a token that Google still accepts.
        from open_webui.models.oauth_sessions import OAuthSessions

        manager = request.app.state.oauth_client_manager
        for toolkit, source in sources.items():
            if 'access_token' not in source:
                continue
            token = await manager.get_oauth_token(owner, source['client_id'])
            if (
                not token
                or token.get('access_token') != source['access_token']
                or not _read_only_scopes(token.get('scope'), toolkit)
            ):
                return False
            session = await OAuthSessions.get_session_by_provider_and_user_id(source['client_id'], owner)
            if (
                not session or google_grant_version(session.token, toolkit) != source['version']
                or google_grant_owner(current.email, session.id, session.token) != source['owner']
            ):
                return False
        if await has_active_runs(app.state.redis, chat_id):
            defer = True
            return False
        async with get_async_db() as db:
            row = await db.get(Chat, chat_id)
            if not _live(row, owner, claim_id, time_ns()):
                return False
            leaf = await idle_wilo_leaf(db, row)
            defer = (
                leaf is False or (leaf and leaf['id']) != parent_id
                or row.meta.get('wilo_activity', {}).get('items', []) != previous.get('items', [])
            )
            return not defer

    content = None
    declined = False
    model = initial_grants = None
    sources = {}
    try:
        async with asyncio.timeout(240 if first_toolkits else 120):
            user, model = await _owner_model(request, owner)
            if model:
                initial_grants = await _eligible_servers(user, model)
                sources = await wilo_connections(request, user, model)
                if first_toolkits is not None:
                    sources = {name: source for name, source in sources.items() if name in first_toolkits}
                if any('access_token' in source for source in sources.values()) and await still_allowed():
                    event_caller = None
                    if intro_id and 'gmail' in (first_toolkits or ()) and 'access_token' in sources.get('gmail', {}):
                        from open_webui.socket.main import get_event_call, get_user_chat_session_id

                        if session_id := await get_user_chat_session_id(owner, chat_id):
                            call = await get_event_call({
                                'user_id': owner, 'chat_id': chat_id, 'message_id': intro_id, 'session_id': session_id,
                            })

                            async def approve(event):
                                nonlocal declined
                                if not await still_allowed():
                                    return {'action': 'cancel'}
                                answer = await call(event)
                                if not isinstance(answer, dict) or not await still_allowed():
                                    return {'action': 'cancel'}
                                choice = answer.get('content')
                                declined = declined or answer.get('action') == 'decline' or (
                                    answer.get('action') == 'accept'
                                    and isinstance(choice, dict)
                                    and choice.get('approval_choice') == 'DENY_ONCE'
                                )
                                return answer

                            event_caller = approve
                    now = datetime.fromtimestamp(time_ns() // NS, WIB)
                    content = await summarize(
                        request, user, chat_id, sources, now, still_allowed,
                        gmail_event_caller=event_caller, activity=activity, read_chats=reads_chats(model),
                    )
                    if not await still_allowed():
                        content = None
                        activity = {**previous, 'result': 'unavailable'}
    except Exception:
        log.warning('Wilo brief generation failed')
        content = None
        activity = {**previous, 'result': 'unavailable'}
    if defer:
        return
    summarized = content is not None
    # Opening the chat starts a failed first brief again, so that one must not repeat the list each time.
    if model and (summarized or declined or first_toolkits is None):
        # The request list is saved data. It still reaches the employee when Google or the model fails.
        try:
            now = datetime.fromtimestamp(time_ns() // NS, WIB)
            week = await week_brief(request, user, chat_id, now, activity) if await still_allowed() else None
            now = datetime.fromtimestamp(time_ns() // NS, WIB)  # The model may have taken a while for the week.
            if not await still_allowed():
                content, activity = None, {**previous, 'result': 'unavailable'}
            # Read it last, so a sign-in that just ended does not post old titles.
            elif lines := '\n\n'.join(filter(None, (await brief_requests(user, model, now, activity), week))):
                content = f'{lines}\n\n{content}' if content else lines
                if activity['result'] == 'unavailable':
                    tried = any(source.get('action') != 'connect' for source in sources.values())
                    activity['result'] = 'partial' if tried else 'posted'
        except Exception:
            log.warning('Wilo request list failed')
            # None of it was posted, so the next brief has it.
            activity |= {key: previous.get(key) for key in ('week', 'targets_at', 'requests_at', 'tips_at', 'actions_at')}
            activity.pop('telling', None)
        if defer:
            return
    message_id = None
    async with Chats._chat_transaction(chat_id) as (db, chat):
        now_ns = time_ns()
        if not _live(chat, owner, claim_id, now_ns):
            return
        current_activity = chat.meta.get('wilo_activity', {})
        if current_activity.get('items', []) != previous.get('items', []):
            return
        if content:
            leaf = await idle_wilo_leaf(db, chat)
            if leaf is False or (leaf and leaf['id']) != parent_id:
                return
            message_id = await Chats.append_wilo_message(db, chat, leaf, content, now_ns // NS)
            activity['brief_message_id'] = message_id
            await mark_told(db, owner, activity)
        activity['last_at'] = now_ns // NS
        if 'source_checks' in current_activity:
            activity['source_checks'] = current_activity['source_checks']
        chat.meta = {**chat.meta, 'wilo_activity': activity}
        # A list without a Google summary must not use up the first brief that Google's connection starts.
        _advance(chat, now_ns, first_done=(message_id is not None and summarized) or declined)
    if message_id or (first_toolkits and intro_id):
        await reload_wilo_chat(owner, chat_id, message_id or intro_id)
    if message_id:
        from open_webui.utils.wilo_push import send_native_push

        await send_native_push(owner, f'wilo.brief:{message_id}', target={'kind': 'message', 'id': message_id})
