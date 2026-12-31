"""What cannot wait for the morning brief: a message in Wilo's chat, and a notification on the person's own devices."""

import asyncio
import base64
import hashlib
import hmac
import logging
import re
from datetime import datetime
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import delete, exists, or_, select

from open_webui.env import WEBUI_SECRET_KEY
from open_webui.internal.db import get_async_db
from open_webui.models.chats import Chat, Chats, _wilo_chat_id, is_owner_wilo_chat
from open_webui.models.config import Config
from open_webui.models.wilo import WiloDevice, WiloItem
from open_webui.runs import has_active_runs
from open_webui.utils.session_pool import cleanup_response, get_session
from open_webui.utils.wilo import WIB, _owner_model, idle_wilo_leaf, reload_wilo_chat
from open_webui.utils.wilo_push import send_native_push
from open_webui.utils.wilo_sources import mark_told, source_modes, urgent_items, urgent_lines, urgent_sources
from open_webui.utils.wilo_targets import HOLIDAYS_KEY
from open_webui.utils.wilo_work import requests_view

log = logging.getLogger(__name__)

ALERTS_KEY = 'wilo.alerts'  # Whether Wilo also speaks up about new email. See wilo_alerts.
HOURS = range(8, 17)
MOST = 3  # Messages a day, about V3 and email together.
_GAP = 3 * 3600  # Between two about V3, so someone who starts to wait in the afternoon is not left for tomorrow.
_DEVICES = 10
_KEEP_SECONDS = 4 * 3600  # How long a push service waits for a device that is off.
_PUSH_HOSTS = re.compile(
    # Chrome also uses jmt17: https://chromium.googlesource.com/chromium/src/+/main/components/push_messaging
    r'fcm\.googleapis\.com|jmt17\.google\.com|updates\.push\.services\.mozilla\.com|web\.push\.apple\.com'
    r'|[a-z0-9-]+\.notify\.windows\.com'
)
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_posting = asyncio.Lock()


async def post_urgent(app) -> None:
    """One message per person with everything urgent that is new, Monday to Saturday from 08.00 to 17.00."""
    from open_webui.utils.automations import _build_request

    now = datetime.now(WIB)
    if _posting.locked() or now.weekday() == 6 or now.hour not in HOURS:
        return
    try:
        if now.date().isoformat() in (await Config.get(HOLIDAYS_KEY) or ()):
            return
        async with _posting:
            for user_id in await _waiting(int(time())):
                try:
                    await _post(_build_request(app), user_id)
                except Exception as error:
                    # The error can hold what the message says. Log only what kind it was.
                    log.warning('Wilo could not post something urgent: %s', type(error).__name__)
    except Exception:
        log.warning('Wilo urgent check failed')


async def _waiting(now: int) -> list[str]:
    """People who have something urgent that Wilo did not mention yet, and whose chat can have a message now."""
    if not (names := [name for name, mode in (await urgent_sources()).items() if mode == 'on']):
        return []
    async with get_async_db() as db:
        chats = await db.execute(
            select(Chat.user_id, Chat.wilo_next_brief_at, Chat.meta)
            .where(Chat.wilo_next_brief_at > 0, exists().where(WiloItem.user_id == Chat.user_id, *urgent_items(names, now)))
        )
        return [user_id for user_id, *chat in chats if _may_post(*chat, now)]


def _may_post(next_brief_at: int | None, meta: dict, now: float) -> bool:
    """Not while Wilo is paused, nor while it writes the brief, which will hold this too. And not too often."""
    last = meta.get('wilo_activity', {}).get('urgent_at', 0)
    return (next_brief_at or 0) > 0 and 'wilo_claim_id' not in meta and now >= last + _GAP and may_speak(meta, now)


def may_speak(meta: dict, now: float) -> bool:
    """Whether Wilo can still interrupt this person today."""
    midnight = datetime.fromtimestamp(now, WIB).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return sum(at >= midnight for at in meta.get('wilo_activity', {}).get('spoke_at', ())) < MOST


async def speak_up(db, chat, leaf, content: str, model: dict, now: int) -> tuple[str, set]:
    """Add a message that nobody asked for, and count it. The caller commits it, then calls `notify`."""
    from open_webui.models.notifications import insert_notifications

    message_id = await Chats.append_wilo_message(db, chat, leaf, content, now)
    activity = chat.meta.get('wilo_activity', {})
    chat.meta = {
        **chat.meta,
        'wilo_activity': {
            **activity,
            'spoke_at': [*activity.get('spoke_at', ()), now][-MOST:],
            'urgent_message_id': message_id,
        },
    }
    # Also in the inbox, for whoever works in another chat or has no notifications in the browser.
    told = await insert_notifications(
        recipients={chat.user_id: 'chat.mentioned'}, event_key=f'wilo.urgent:{message_id}', resource_type='chat',
        resource_id=chat.id, object_type='chat_message', object_id=f'{chat.id}-{message_id}',
        data={'model_name': model.get('name') or 'Wilo'}, db=db,
    )
    return message_id, told


async def notify(user_id: str, message_id: str, told: set) -> None:
    from open_webui.models.notifications import emit_changes

    await reload_wilo_chat(user_id, _wilo_chat_id(user_id), message_id)
    await emit_changes(told)
    await asyncio.gather(
        push(user_id),
        send_native_push(user_id, f'wilo.urgent:{message_id}', target={'kind': 'message', 'id': message_id}),
    )


async def _post(request, user_id: str) -> None:
    chat_id = _wilo_chat_id(user_id)
    if await has_active_runs(request.app.state.redis, chat_id):
        return
    async with get_async_db() as db:
        if await idle_wilo_leaf(db, await db.get(Chat, chat_id)) is False:
            return  # They are in the middle of something. Asking for their model and sign-in costs much more.
    user, model = await _owner_model(request, user_id)
    view = await requests_view(user, model) if model else None
    if not view or not view['listed']:
        return  # A recent check with their current sign-in has to say that they may read this.
    modes = await source_modes(user_id)
    async with Chats._chat_transaction(chat_id) as (db, chat):
        now = datetime.now(WIB)
        if (
            now.hour not in HOURS or not is_owner_wilo_chat(chat, user_id)
            or not _may_post(chat.wilo_next_brief_at, chat.meta, now.timestamp())
            or (leaf := await idle_wilo_leaf(db, chat)) is False
        ):
            return
        telling = {}
        if not (content := await urgent_lines(db, user_id, modes, now, telling)):
            return
        message_id, told = await speak_up(db, chat, leaf, content, model, int(now.timestamp()))
        await mark_told(db, user_id, telling)
        chat.meta = {**chat.meta, 'wilo_activity': {**chat.meta['wilo_activity'], 'urgent_at': int(now.timestamp())}}
    await notify(user_id, message_id, told)


def _push_key() -> ec.EllipticCurvePrivateKey:
    """Made from the server's own secret, so every server has the same one and there is no other secret to keep."""
    seed = hmac.new(WEBUI_SECRET_KEY.encode(), b'wilo web push', hashlib.sha256).digest()
    return ec.derive_private_key(int.from_bytes(seed) % (_P256_ORDER - 1) + 1, ec.SECP256R1())


def _public_key() -> str:
    point = _push_key().public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(point).rstrip(b'=').decode()


async def push_view(user_id: str) -> dict | None:
    """What a browser needs to switch notifications on. None while nothing urgent is on for this person."""
    if not await Config.get(ALERTS_KEY) and 'on' not in (await urgent_sources(user_id)).values():
        return None
    async with get_async_db() as db:
        devices = await db.scalars(select(WiloDevice.endpoint).where(WiloDevice.user_id == user_id))
        return {'key': _public_key(), 'devices': list(devices), 'chat': _wilo_chat_id(user_id)}


async def set_device(user_id: str, endpoint: str, on: bool) -> bool:
    """Switch notifications on or off in one browser. False when it is not an address of a known push service."""
    url = urlsplit(endpoint)
    if url.scheme != 'https' or not _PUSH_HOSTS.fullmatch(url.netloc) or len(endpoint) > 1000 or re.search(r'\s', endpoint):
        return False
    async with get_async_db() as db:
        # Whoever switched it on last in this browser gets them. Nobody can switch off someone else's.
        await db.execute(delete(WiloDevice).where(WiloDevice.endpoint == endpoint, or_(on, WiloDevice.user_id == user_id)))
        if on:
            db.add(WiloDevice(id=str(uuid4()), user_id=user_id, endpoint=endpoint, created_at=int(time())))
            await db.flush()
            newest = select(WiloDevice.id).where(WiloDevice.user_id == user_id)
            newest = newest.order_by(WiloDevice.created_at.desc(), WiloDevice.id).limit(_DEVICES)
            keep = list(await db.scalars(newest))
            await db.execute(delete(WiloDevice).where(WiloDevice.user_id == user_id, WiloDevice.id.not_in(keep)))
        await db.commit()
    return True


async def push(user_id: str) -> None:
    """Wake up their devices. The push is empty and the browser shows a fixed text, so no push service reads anything."""
    async with get_async_db() as db:
        devices = dict((await db.execute(select(WiloDevice.id, WiloDevice.endpoint).where(WiloDevice.user_id == user_id))).all())
    if not devices:
        return
    key, public, gone = _push_key(), _public_key(), []
    owner = str(await Config.get('webui.url') or '')
    subject = owner if owner.startswith('https://') else 'mailto:admin@localhost'
    session = await get_session()

    async def send(id: str, endpoint: str) -> None:
        url = urlsplit(endpoint)
        claims = {'aud': f'https://{url.netloc}', 'exp': int(time()) + 12 * 3600, 'sub': subject}
        response = None
        try:
            response = await session.post(endpoint, headers={
                'Authorization': f'vapid t={jwt.encode(claims, key, algorithm="ES256")}, k={public}',
                'TTL': str(_KEEP_SECONDS), 'Urgency': 'high',
            }, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10))
            if response.status in (404, 410):
                gone.append(id)
            elif response.status >= 300:
                log.warning('Wilo push refused by %s: %s', url.netloc, response.status)
        except (aiohttp.ClientError, TimeoutError):
            log.warning('Wilo push service unreachable: %s', url.netloc)
        finally:
            await cleanup_response(response)

    await asyncio.gather(*(send(id, endpoint) for id, endpoint in devices.items()))
    if gone:  # The browser was removed, or its owner took the permission away.
        async with get_async_db() as db:
            await db.execute(delete(WiloDevice).where(WiloDevice.id.in_(gone)))
            await db.commit()
