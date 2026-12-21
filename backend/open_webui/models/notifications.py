"""Persistent, per-recipient inbox activity. Writers never commit the caller's transaction."""

import logging
import re
import time
from typing import Annotated, Literal
from uuid import uuid4

from open_webui.internal.db import Base
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import JSON, BigInteger, CheckConstraint, Column, Index, Text, UniqueConstraint, delete, func, update

log = logging.getLogger(__name__)


class Notification(Base):
    __tablename__ = 'notification'
    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    event_type = Column(Text, nullable=False)
    event_key = Column(Text, nullable=False)
    actor_type = Column(Text, nullable=False)
    actor_id = Column(Text, nullable=True)
    resource_type = Column(Text, nullable=True)
    resource_id = Column(Text, nullable=True)
    object_type = Column(Text, nullable=True)
    object_id = Column(Text, nullable=True)
    data = Column(JSON, nullable=False)
    seen_at = Column(BigInteger, nullable=True)
    read_at = Column(BigInteger, nullable=True)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)
    __table_args__ = (
        UniqueConstraint('user_id', 'event_key', name='uq_notification_occurrence'),
        CheckConstraint('(resource_type IS NULL) = (resource_id IS NULL)', name='ck_notification_resource'),
        CheckConstraint('(object_type IS NULL) = (object_id IS NULL)', name='ck_notification_object'),
        CheckConstraint("actor_type IN ('user', 'system')", name='ck_notification_actor'),
        Index('ix_notification_user_created', 'user_id', 'created_at', 'id'),
        Index(
            'ix_notification_unseen',
            'user_id',
            'created_at',
            'id',
            sqlite_where=seen_at.is_(None),
            postgresql_where=seen_at.is_(None),
        ),
        Index('ix_notification_resource', 'resource_type', 'resource_id'),
        Index('ix_notification_object', 'object_type', 'object_id'),
    )


class NotificationData(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ReminderData(NotificationData):
    start_at: int


class ChatMentionData(NotificationData):
    model_name: str


class TaskAssignedData(NotificationData):
    number: int


class SystemData(NotificationData):
    message: str = Field(min_length=1, max_length=2000)


DatasetRevision = Annotated[str, Field(pattern=r'^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$')]
DatasetEmail = Annotated[str, Field(max_length=254, pattern=r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+$")]
DatasetStatus = Literal['pending', 'approved', 'rejected', 'revoked', 'stale']


class DatasetScope(NotificationData):
    dataset_id: DatasetRevision
    name: str = Field(min_length=1, max_length=48)
    slug: str = Field(pattern=r'^[a-z][a-z0-9-]{1,38}[a-z0-9]$')
    revision: DatasetRevision
    app_owner: DatasetEmail
    permissions: dict[Literal['insert', 'select', 'update', 'delete'], StrictBool | Literal['own', 'all']] = Field(
        min_length=1
    )
    viewers: list[DatasetEmail] = Field(min_length=1, max_length=50)

    @field_validator('permissions')
    @classmethod
    def validate_permissions(cls, permissions):
        if any(
            value is not True if key == 'insert' else value not in ('own', 'all') for key, value in permissions.items()
        ):
            raise ValueError('Invalid dataset permissions')
        return permissions


class DatasetData(DatasetScope):
    status: DatasetStatus
    # Keep this identity binding in storage, not in the inbox response.
    recipient_email: DatasetEmail


DATASET_EVENT_STATUSES = {
    'dataset.requested': 'pending',
    'dataset.approved': 'approved',
    'dataset.rejected': 'rejected',
    'dataset.revoked': 'revoked',
}


def _validate_app_access_slug(value: str) -> str:
    if value == 'publisher' or value.endswith('-preview'):
        raise ValueError('Invalid Sites production slug')
    return value


def _validate_app_access_title(value: str) -> str:
    # Match JavaScript trim for the characters allowed in a Sites title.
    if not re.search(r'[^ \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]', value) or (
        not value.isascii() and len(value.encode('utf-8')) > 160
    ):
        raise ValueError('Invalid Sites app title')
    return value


AppAccessSlug = Annotated[
    str, Field(strict=True, pattern=r'^[a-z][a-z0-9-]{1,38}[a-z0-9]$'), AfterValidator(_validate_app_access_slug)
]
AppAccessTitle = Annotated[
    str,
    Field(strict=True, min_length=1, max_length=160, pattern=r'^[^\x00-\x1f\x7f]+$'),
    AfterValidator(_validate_app_access_title),
]


class AppAccessScope(NotificationData):
    model_config = ConfigDict(strict=True)

    title: AppAccessTitle
    slug: AppAccessSlug
    revision: DatasetRevision
    requested_role: Literal['viewer', 'editor'] = 'viewer'


class AppAccessData(AppAccessScope):
    status: Literal['pending', 'approved', 'rejected', 'stale']
    recipient_email: DatasetEmail


class AppAccessRequestData(AppAccessData):
    requester: DatasetEmail


class AppAccessChangeData(AppAccessScope):
    # Read-only owner action notice. requested_role is the new role, or the removed role on revoke.
    status: Literal['changed', 'revoked']
    recipient_email: DatasetEmail


APP_ACCESS_EVENT_STATUSES = {
    'app_access.requested': 'pending',
    'app_access.approved': 'approved',
    'app_access.rejected': 'rejected',
    'app_access.changed': 'changed',
    'app_access.revoked': 'revoked',
}


DATA_TYPES = {
    **dict.fromkeys(DATASET_EVENT_STATUSES, DatasetData),
    'app_access.requested': AppAccessRequestData,
    'app_access.approved': AppAccessData,
    'app_access.rejected': AppAccessData,
    'app_access.changed': AppAccessChangeData,
    'app_access.revoked': AppAccessChangeData,
    'comment.created': NotificationData,
    'comment.replied': NotificationData,
    'comment.mentioned': NotificationData,
    'channel.mentioned': NotificationData,
    'chat.mentioned': ChatMentionData,
    'channel.replied': NotificationData,
    'calendar.alert_triggered': ReminderData,
    'automation.run_failed': NotificationData,
    'task.assigned': TaskAssignedData,
    'system.announcement': SystemData,
}


async def emit_changes(user_ids):
    from open_webui.socket.main import sio

    for user_id in user_ids:
        try:
            await sio.emit('events', {'data': {'type': 'notifications:changed'}}, room=f'user:{user_id}')
        except Exception:
            log.exception('Could not broadcast inbox change for %s', user_id)


async def insert_notifications(
    *,
    recipients,
    event_key,
    actor_id=None,
    resource_type=None,
    resource_id=None,
    object_type=None,
    object_id=None,
    data=None,
    db,
):
    """recipients maps user IDs to event types; the producer chooses the strongest reason."""
    from open_webui.models.config import Config
    from open_webui.utils.inbox import eligible_recipients, validate_source

    if not recipients or not await Config.get('notifications.enable'):
        return set()
    if not event_key or len(event_key) > 512:
        raise ValueError('Invalid notification occurrence')
    payloads = {kind: DATA_TYPES[kind].model_validate(data or {}).model_dump() for kind in set(recipients.values())}
    for event_type in payloads:
        await validate_source(event_type, resource_type, resource_id, object_type, object_id, db=db)
    recipients = await eligible_recipients(recipients, resource_type, resource_id, actor_id, db=db)
    if not recipients:
        return set()
    dialect = db.get_bind().dialect.name
    if dialect == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise ValueError('Inbox requires SQLite or PostgreSQL')
    try:
        now = time.time_ns()
        result = await db.execute(
            insert(Notification)
            .on_conflict_do_nothing(index_elements=['user_id', 'event_key'])
            .returning(Notification.user_id),
            [
                dict(
                    id=str(uuid4()),
                    user_id=user_id,
                    event_type=event_type,
                    event_key=event_key,
                    actor_type='user' if actor_id else 'system',
                    actor_id=actor_id,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    object_type=object_type,
                    object_id=object_id,
                    data=payloads[event_type],
                    created_at=now,
                    updated_at=now,
                )
                for user_id, event_type in recipients.items()
            ],
        )
        return set(result.scalars().all())
    except Exception:
        log.exception('Inbox insertion failed for occurrence %s', event_key)
        raise


async def delete_notifications(*, resource_type=None, resource_ids=None, object_type=None, object_ids=None, db):
    condition = (
        (Notification.resource_type == resource_type) & Notification.resource_id.in_(resource_ids)
        if resource_type
        else (Notification.object_type == object_type) & Notification.object_id.in_(object_ids)
    )
    recipients = (
        (await db.execute(delete(Notification).where(condition).returning(Notification.user_id))).scalars().all()
    )
    return set(recipients)


async def update_notifications_read_at_by_resource_id(
    *, user_id: str, resource_type: str, resource_id: str, db
) -> bool:
    now = time.time_ns()
    result = await db.execute(
        update(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.resource_type == resource_type,
            Notification.resource_id == resource_id,
            Notification.read_at.is_(None),
        )
        .values(
            seen_at=func.coalesce(Notification.seen_at, now),
            read_at=now,
            updated_at=now,
        )
    )
    return result.rowcount > 0


async def delete_user_notifications(user_id, db):
    await db.execute(delete(Notification).where(Notification.user_id == user_id))
    await db.execute(update(Notification).where(Notification.actor_id == user_id).values(actor_id=None))
