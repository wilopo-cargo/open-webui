import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException


@pytest.mark.parametrize(
    ('sync_name', 'deliver_name', 'feed'),
    [
        ('sync_dataset_events', 'deliver_dataset_events', 'dataset-events'),
        ('sync_app_access_events', 'deliver_app_access_events', 'app-access-events'),
    ],
)
def test_sites_commits_before_ack_and_does_not_follow_redirects(monkeypatch, sync_name, deliver_name, feed):
    from open_webui.utils import sites

    url = 'https://publisher.example.test'
    secret = 'local-test-signing-secret-not-for-production'
    valves = {'PUBLISHER_URL': url, 'PUBLISHER_TOKEN': 'fixture', 'OPENWEBUI_JWT_SECRET': secret}
    monkeypatch.setattr(sites, 'PUBLISHER', url)
    monkeypatch.setattr(sites, 'ENABLE_TOOLS', True)
    enabled = AsyncMock(return_value=True)
    monkeypatch.setattr(sites.Config, 'get', enabled)
    monkeypatch.setattr(sites.Tools, 'is_tool_active', AsyncMock(return_value=True))
    monkeypatch.setattr(sites.Tools, 'get_tool_valves_by_id', AsyncMock(return_value=valves))
    revision = str(uuid4())
    events = [{'revision': revision}, {'revision': str(uuid4())}]
    deliver = AsyncMock(side_effect=[RuntimeError('commit failed'), [revision]])
    monkeypatch.setattr(sites, deliver_name, deliver)
    sync = getattr(sites, sync_name)
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = SimpleNamespace(
        status=200, json=AsyncMock(return_value={'events': events})
    )
    session.post.return_value.__aenter__.return_value = SimpleNamespace(
        status=200, json=AsyncMock(return_value={'ok': True})
    )

    with pytest.raises(RuntimeError, match='commit failed'):
        asyncio.run(sync(session))
    session.post.assert_not_called()
    asyncio.run(sync(session))
    assert session.get.call_args.args == (f'{url}/internal/{feed}',)
    assert session.post.call_args.args == (f'{url}/internal/{feed}/ack',)
    assert session.post.call_args.kwargs['json'] == {'revisions': [revision]}
    for method in (session.get, session.post):
        options = method.call_args.kwargs
        assert not options['allow_redirects']
        claims = jwt.decode(
            options['headers']['X-Sites-Inbox-Jwt'], secret, algorithms=['HS256'], audience='wilopo-sites-inbox'
        )
        assert claims['sub'] == 'wilopo_sites' and 'email' not in claims
    enabled.return_value = False
    asyncio.run(sync(session))
    enabled.return_value = True
    valves['PUBLISHER_URL'] = 'https://other.example.test'
    asyncio.run(sync(session))
    assert session.get.call_count == 2
    assert session.post.call_count == 1

    valves['PUBLISHER_URL'] = url
    session.get.return_value.__aenter__.return_value.status = 302
    with pytest.raises(RuntimeError, match='fetch failed'):
        asyncio.run(sync(session))
    assert deliver.await_count == 2
    assert session.post.call_count == 1


@pytest.mark.parametrize('failed_feed', ['dataset', 'app_access'])
def test_sites_poll_attempts_both_feeds_when_one_fails(monkeypatch, failed_feed):
    from open_webui.utils import sites

    session = MagicMock()
    session_context = MagicMock()
    session_context.__aenter__.return_value = session
    monkeypatch.setattr(sites.aiohttp, 'ClientSession', MagicMock(return_value=session_context))
    feeds = {'dataset': AsyncMock(), 'app_access': AsyncMock()}
    feeds[failed_feed].side_effect = RuntimeError('one feed failed')
    monkeypatch.setattr(sites, 'sync_dataset_events', feeds['dataset'])
    monkeypatch.setattr(sites, 'sync_app_access_events', feeds['app_access'])
    monkeypatch.setattr(sites.asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sites.sites_inbox_loop())
    for sync in feeds.values():
        sync.assert_awaited_once_with(session)


def test_reject_cannot_revoke_a_newer_grant(monkeypatch):
    from open_webui.utils import sites, tools

    user = SimpleNamespace(id='owner', email='owner@example.test')
    data = {'dataset_id': 'dataset', 'slug': 'report', 'revision': 'pending-version'}
    decide = AsyncMock(return_value=json.dumps({'status': 409}))
    monkeypatch.setattr(sites, 'publisher_valves', AsyncMock(return_value={'PUBLISHER_URL': 'https://sites.test'}))
    monkeypatch.setattr(tools, 'get_tools', AsyncMock(return_value={'decide_dataset_access': {'callable': decide}}))
    with pytest.raises(HTTPException) as error:
        asyncio.run(sites.decide_dataset(None, user, data, 'reject'))
    assert error.value.status_code == 409
    decide.assert_awaited_once_with(**data, decision='revoke', confirmation=True)


@pytest.mark.parametrize('prior_status', [None, 'pending', 'approved', 'rejected'])
def test_app_access_supersession(monkeypatch, prior_status):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from open_webui.internal import db as database
    from open_webui.models.config import Config
    from open_webui.models.notifications import Notification
    from open_webui.models.users import User
    from open_webui.utils import inbox

    async def check():
        engine = create_async_engine('sqlite+aiosqlite://')
        sessions = async_sessionmaker(engine)
        monkeypatch.setattr(database, 'get_async_db_context', sessions)
        monkeypatch.setattr(Config, 'get', AsyncMock(return_value=True))
        monkeypatch.setattr(inbox, 'resource_access', AsyncMock(return_value=({}, {})))
        emit = AsyncMock()
        monkeypatch.setattr(inbox, 'emit_changes', emit)

        async def notifications():
            async with sessions() as db:
                return {row.event_key: row for row in await db.scalars(select(Notification))}

        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda db: Notification.metadata.create_all(db, tables=[Notification.__table__, User.__table__])
                )
            async with sessions() as db:
                db.add_all(
                    User(id=user, name=user, email=f'{user}@example.test', role='user')
                    for user in ('owner', 'requester')
                )
                await db.commit()

            original_revision, replacement_revision, supersession_revision = (str(uuid4()) for _ in range(3))
            original_key = f'app_access:{original_revision}:{original_revision}'
            replacement_key = f'app_access:{replacement_revision}:{replacement_revision}'
            original = {
                'event': 'requested',
                'title': 'Finance requests',
                'slug': 'finance-requests',
                'owner': 'owner@example.test',
                'requester': 'requester@example.test',
                'revision': original_revision,
                'request_revision': original_revision,
            }
            if prior_status is not None:
                original['requested_role'] = 'editor'
                await inbox.deliver_app_access_events([original])

            outcome_revision = str(uuid4())
            outcome_key = f'app_access:{original_revision}:{outcome_revision}'
            terminal = prior_status in ('approved', 'rejected')
            if terminal:
                await inbox.deliver_app_access_events([{**original, 'event': prior_status, 'revision': outcome_revision}])
            before = await notifications()

            superseded = {**original, 'event': 'superseded', 'revision': supersession_revision}
            invalid = [
                {**superseded, 'revision': original_revision},
                {**superseded, 'requested_role': 'owner'},
            ]
            assert await inbox.deliver_app_access_events(invalid) == []
            emit.reset_mock()
            assert await inbox.deliver_app_access_events([superseded, superseded]) == [supersession_revision]
            emit.assert_awaited_once_with(set() if terminal else {'owner'})

            replacement = {
                **original,
                'revision': replacement_revision,
                'request_revision': replacement_revision,
                'requested_role': 'editor' if prior_status is None else 'viewer',
            }
            emit.reset_mock()
            assert await inbox.deliver_app_access_events([replacement, original, superseded, replacement]) == [
                replacement_revision,
                original_revision,
                supersession_revision,
            ]
            emit.assert_awaited_once_with({'owner'})

            rows = await notifications()
            expected_keys = {original_key, replacement_key}
            if terminal:
                expected_keys.add(outcome_key)
            assert rows.keys() == expected_keys
            old, new = rows[original_key], rows[replacement_key]
            assert (old.user_id, old.event_type, old.object_id) == ('owner', 'app_access.requested', original_revision)
            assert old.data == {
                'title': original['title'],
                'slug': original['slug'],
                'revision': original_revision,
                'requester': original['requester'],
                'recipient_email': original['owner'],
                'requested_role': original.get('requested_role', 'viewer'),
                'status': prior_status if terminal else 'stale',
            }
            assert (new.user_id, new.event_type, new.object_id) == ('owner', 'app_access.requested', replacement_revision)
            assert new.data['status'] == 'pending' and new.data['requested_role'] == replacement['requested_role']
            if original_key in before:
                assert old.id == before[original_key].id
            if terminal:
                assert old.updated_at == before[original_key].updated_at
                outcome = rows[outcome_key]
                assert (outcome.user_id, outcome.event_type) == ('requester', f'app_access.{prior_status}')
                assert outcome.data == before[outcome_key].data
                assert outcome.data['requested_role'] == 'editor'

            emit.reset_mock()
            await inbox.deliver_app_access_events([superseded, original, replacement])
            emit.assert_awaited_once_with(set())
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_app_access_role_notices_are_deduplicated_read_only_and_recipient_bound(monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from open_webui.internal import db as database
    from open_webui.models.config import Config
    from open_webui.models.notifications import Notification
    from open_webui.models.users import User
    from open_webui.utils import inbox

    async def check():
        engine = create_async_engine('sqlite+aiosqlite://')
        sessions = async_sessionmaker(engine)
        monkeypatch.setattr(database, 'get_async_db_context', sessions)
        monkeypatch.setattr(Config, 'get', AsyncMock(return_value=True))
        monkeypatch.setattr(inbox, 'resource_access', AsyncMock(return_value=({}, {})))
        emit = AsyncMock()
        monkeypatch.setattr(inbox, 'emit_changes', emit)

        async def rows():
            async with sessions() as db:
                return {
                    row.event_key: SimpleNamespace(
                        id=row.id,
                        user_id=row.user_id,
                        event_type=row.event_type,
                        object_type=row.object_type,
                        object_id=row.object_id,
                        data=row.data,
                        updated_at=row.updated_at,
                    )
                    for row in await db.scalars(select(Notification))
                }

        async def visible(user):
            async with sessions() as db:
                clause = inbox.sites_access_visible_clause(user, 'app_access')
                return set(await db.scalars(select(Notification.event_key).where(clause)))

        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda db: Notification.metadata.create_all(db, tables=[Notification.__table__, User.__table__])
                )
            async with sessions() as db:
                db.add_all(
                    User(id=user, name=user, email=f'{user}@example.test', role='user')
                    for user in ('owner', 'requester', 'other')
                )
                await db.commit()
            people = {
                user: SimpleNamespace(id=user, email=f'{user}@example.test', role='user')
                for user in ('owner', 'requester', 'other')
            }

            request_revision, revision = str(uuid4()), str(uuid4())
            changed = {
                'event': 'changed',
                'title': 'Finance requests',
                'slug': 'finance-requests',
                'owner': 'owner@example.test',
                'requester': 'requester@example.test',
                'requested_role': 'editor',
                'revision': revision,
                'request_revision': request_revision,
            }
            # Missing or unknown roles and a request-style revision are invalid and are not acknowledged.
            invalid = [
                {key: value for key, value in changed.items() if key != 'requested_role'},
                {**changed, 'requested_role': 'owner'},
                {**changed, 'revision': request_revision},
            ]
            assert await inbox.deliver_app_access_events(invalid) == []
            assert await rows() == {}

            emit.reset_mock()
            assert await inbox.deliver_app_access_events([changed, changed]) == [revision]
            emit.assert_awaited_once_with({'requester'})
            key = f'app_access:{request_revision}:{revision}'
            row = (await rows())[key]
            assert (row.user_id, row.event_type, row.object_type, row.object_id) == (
                'requester',
                'app_access.changed',
                'app_access',
                request_revision,
            )
            assert row.data == {
                'title': changed['title'],
                'slug': changed['slug'],
                'revision': revision,
                'requested_role': 'editor',
                'status': 'changed',
                'recipient_email': changed['requester'],
            }
            assert await visible(people['requester']) == {key}
            assert await visible(people['owner']) == await visible(people['other']) == set()
            assert inbox.sites_access_item_data(row.event_type, row.data)['slug'] == changed['slug']

            emit.reset_mock()
            assert await inbox.deliver_app_access_events([changed]) == [revision]
            emit.assert_awaited_once_with(set())
            assert list(await rows()) == [key]

            # A revoke is distinct, keeps the removed role, and never exposes the slug in the item.
            revoke_request, revoke_revision = str(uuid4()), str(uuid4())
            revoked = {
                **changed,
                'event': 'revoked',
                'requested_role': 'viewer',
                'revision': revoke_revision,
                'request_revision': revoke_request,
            }
            assert await inbox.deliver_app_access_events([revoked, revoked]) == [revoke_revision]
            revoked_row = (await rows())[f'app_access:{revoke_request}:{revoke_revision}']
            assert (revoked_row.user_id, revoked_row.event_type, revoked_row.data['status']) == (
                'requester',
                'app_access.revoked',
                'revoked',
            )
            item = inbox.sites_access_item_data(revoked_row.event_type, revoked_row.data)
            assert item == {
                'title': revoked['title'],
                'revision': revoke_revision,
                'requested_role': 'viewer',
                'status': 'revoked',
            }

            # A notice cannot resolve, replace or sit on the object of an owner approval request.
            pending_revision = str(uuid4())
            pending = {
                **changed,
                'event': 'requested',
                'revision': pending_revision,
                'request_revision': pending_revision,
            }
            assert await inbox.deliver_app_access_events([pending]) == [pending_revision]
            before = await rows()
            hostile = {**changed, 'event': 'revoked', 'revision': str(uuid4()), 'request_revision': pending_revision}
            assert await inbox.deliver_app_access_events([hostile]) == [hostile['revision']]
            assert await rows() == before
            assert before[f'app_access:{pending_revision}:{pending_revision}'].data['status'] == 'pending'

            # An employee who is no longer an eligible recipient gets no notice, and the owner never receives one.
            missing = {
                **changed,
                'revision': str(uuid4()),
                'request_revision': str(uuid4()),
                'requester': 'missing@example.test',
            }
            assert await inbox.deliver_app_access_events([missing]) == [missing['revision']]
            assert len(await rows()) == len(before)
        finally:
            await engine.dispose()

    asyncio.run(check())


@pytest.mark.parametrize(
    ('event_type', 'role', 'show_slug'),
    [
        ('app_access.requested', 'viewer', True),
        ('app_access.rejected', 'viewer', False),
        ('app_access.changed', 'viewer', True),
        ('app_access.revoked', 'viewer', False),
        ('dataset.requested', None, True),
    ],
)
def test_historical_inbox_data(event_type, role, show_slug):
    from open_webui.utils.inbox import sites_access_item_data

    data = {'recipient_email': 'person@example.test', 'slug': 'finance-requests'}
    expected = {'slug': data['slug']} if show_slug else {}
    if role is not None:
        expected['requested_role'] = role
    assert sites_access_item_data(event_type, data) == expected
