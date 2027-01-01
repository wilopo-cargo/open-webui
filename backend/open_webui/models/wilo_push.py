"""Native push consent belongs to one renewable session, not the browser's Web Push subscription."""

from time import time, time_ns
from uuid import uuid4

from open_webui.internal.db import Base, get_async_db
from open_webui.models.auth_sessions import AuthSession
from open_webui.models.auths import Auth
from open_webui.models.chats import Chat, Chats, _wilo_chat_id, is_owner_wilo_chat
from open_webui.models.users import User
from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Index, String, Text, case, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

_MAX_DEVICES = 10
_EVENT_RETENTION = 7 * 86400


class WiloPushDevice(Base):
    __tablename__ = 'wilo_push_device'

    session_id = Column(Text, ForeignKey('auth_session.id', ondelete='CASCADE'), primary_key=True)
    user_id = Column(String, ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    session_stamp = Column(Text, nullable=True)
    token = Column(Text, unique=True, nullable=True)  # None after FCM rejects the token; consent still stands.
    binding_token = Column(Text, unique=True, nullable=False)
    updated_at = Column(BigInteger, nullable=False)

    __table_args__ = (Index('idx_wilo_push_device_user', 'user_id'),)


class WiloPushEvent(Base):
    __tablename__ = 'wilo_push_event'

    user_id = Column(String, ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    event_hash = Column(Text, primary_key=True)
    sent_at = Column(BigInteger, nullable=False)

    occurrence = Column(String(32))
    destination = Column(JSON)

    __table_args__ = (
        Index('idx_wilo_push_event_sent', 'sent_at'),
        Index('idx_wilo_push_occurrence', 'occurrence', unique=True),
    )


def _sessions(now):
    from open_webui.utils.auth import VERIFIED_USER_ROLES

    return (
        select(AuthSession.id)
        .join(Auth, Auth.id == AuthSession.user_id)
        .join(User, User.id == Auth.id)
        .where(
            AuthSession.refresh_token_id.is_not(None),
            AuthSession.expires_at > now,
            Auth.active.is_(True),
            User.role.in_(VERIFIED_USER_ROLES),
        )
    )


def _live_device(now):
    return _sessions(now).where(
        AuthSession.id == WiloPushDevice.session_id,
        AuthSession.user_id == WiloPushDevice.user_id,
        Auth.session_stamp.is_not_distinct_from(WiloPushDevice.session_stamp),
    ).exists()


def _device(user_id, session_id):
    return (WiloPushDevice.user_id == user_id, WiloPushDevice.session_id == session_id)


def _insert(db):
    return sqlite_insert if db.get_bind().dialect.name == 'sqlite' else pg_insert


async def push_registration(user_id: str, session_id: str) -> tuple[str | None, bool]:
    async with get_async_db() as db:
        row = (await db.execute(
            select(WiloPushDevice.binding_token, WiloPushDevice.token.is_(None))
            .where(*_device(user_id, session_id), _live_device(int(time())))
        )).one_or_none()
        return (row[0], row[1]) if row else (None, False)


async def register_push(
    user_id: str, session_id: str, session_stamp: str | None, token: str, expected: str | None,
) -> str | None:
    async with Chats._chat_transaction(_wilo_chat_id(user_id)) as (db, chat):
        if not is_owner_wilo_chat(chat, user_id) or chat.wilo_next_brief_at is None:
            return None
        now = int(time())
        # A dead session cannot reserve a token. Never move one from a different live session.
        await db.execute(delete(WiloPushDevice).where(
            or_(WiloPushDevice.user_id == user_id, WiloPushDevice.token == token), ~_live_device(now),
        ))
        if not await db.scalar(_sessions(now).where(
            AuthSession.id == session_id, AuthSession.user_id == user_id,
            Auth.session_stamp.is_not_distinct_from(session_stamp),
        )):
            return None

        binding = uuid4().hex
        replacement = case((WiloPushDevice.token == token, WiloPushDevice.binding_token), else_=binding)
        values = dict(token=token, binding_token=replacement, updated_at=time_ns())
        if expected is None:
            statement = _insert(db)(WiloPushDevice).values(
                **{**values, 'binding_token': binding}, user_id=user_id, session_id=session_id,
                session_stamp=session_stamp,
            ).on_conflict_do_update(
                index_elements=['session_id'], set_=values, where=WiloPushDevice.user_id == user_id,
            )
        else:
            # A delayed refresh must not restore a registration the user disabled or replaced.
            statement = update(WiloPushDevice).where(
                *_device(user_id, session_id), WiloPushDevice.binding_token == expected,
            ).values(**values)
        binding = await db.scalar(statement.returning(WiloPushDevice.binding_token))
        if binding is not None:
            keep = select(WiloPushDevice.session_id).where(WiloPushDevice.user_id == user_id).order_by(
                WiloPushDevice.updated_at.desc(), WiloPushDevice.session_id,
            ).limit(_MAX_DEVICES)
            await db.execute(delete(WiloPushDevice).where(
                WiloPushDevice.user_id == user_id, WiloPushDevice.session_id.not_in(keep),
            ))
        return binding


async def unregister_push(user_id: str, session_id: str) -> None:
    async with get_async_db() as db:
        await db.execute(delete(WiloPushDevice).where(*_device(user_id, session_id)))
        await db.commit()


async def delete_wilo_push(user_id: str, db) -> None:
    await db.execute(delete(WiloPushDevice).where(WiloPushDevice.user_id == user_id))
    await db.execute(delete(WiloPushEvent).where(WiloPushEvent.user_id == user_id))


def _targets(user_id, now):
    opted_in = select(Chat.id).where(
        Chat.id == _wilo_chat_id(user_id), Chat.user_id == user_id,
        Chat.meta['wilo'].as_boolean().is_(True), Chat.wilo_next_brief_at.is_not(None),
    ).exists()
    return select(WiloPushDevice.token, WiloPushDevice.binding_token).where(
        WiloPushDevice.user_id == user_id, WiloPushDevice.token.is_not(None), _live_device(now), opted_in,
    )


async def has_push_targets(user_id: str) -> bool:
    async with get_async_db() as db:
        return bool(await db.scalar(select(_targets(user_id, int(time())).exists())))


async def push_destination(user_id: str, session_id: str, binding: str, occurrence: str) -> dict | None:
    now = int(time())
    async with get_async_db() as db:
        device = _targets(user_id, now).where(
            WiloPushDevice.session_id == session_id, WiloPushDevice.binding_token == binding,
        )
        return await db.scalar(select(WiloPushEvent.destination).where(
            device.exists(), WiloPushEvent.user_id == user_id, WiloPushEvent.occurrence == occurrence,
            WiloPushEvent.sent_at >= now - _EVENT_RETENTION,
        ))


async def claim_push(user_id: str, event_hash: str, occurrence: str, destination: dict | None):
    """Claim before sending. Do not retry a send when FCM may already have accepted it."""
    async with Chats._chat_transaction(_wilo_chat_id(user_id)) as (db, chat):
        if not is_owner_wilo_chat(chat, user_id) or chat.wilo_next_brief_at is None:
            return ()
        now = int(time())
        targets = (await db.execute(
            _targets(user_id, now).order_by(WiloPushDevice.updated_at.desc()).limit(_MAX_DEVICES),
        )).all()
        if not targets:
            return ()
        await db.execute(delete(WiloPushEvent).where(WiloPushEvent.sent_at < now - _EVENT_RETENTION))
        claimed = await db.scalar(
            _insert(db)(WiloPushEvent).values(
                user_id=user_id, event_hash=event_hash, sent_at=now, occurrence=occurrence, destination=destination,
            )
            .on_conflict_do_nothing(index_elements=['user_id', 'event_hash']).returning(WiloPushEvent.event_hash),
        )
        return targets if claimed else ()


async def forget_push_tokens(bindings: list[str]) -> None:
    if bindings:
        async with get_async_db() as db:
            # The binding changes when the token changes. A late FCM response cannot remove the replacement.
            await db.execute(update(WiloPushDevice).where(WiloPushDevice.binding_token.in_(bindings)).values(token=None))
            await db.commit()
