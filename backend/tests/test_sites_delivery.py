import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import HTTPException


def test_sites_commits_before_ack_and_does_not_follow_redirects(monkeypatch):
    from open_webui.utils import sites

    url = 'https://publisher.example.test'
    secret = 'local-test-signing-secret-not-for-production'
    valves = {'PUBLISHER_URL': url, 'PUBLISHER_TOKEN': 'fixture', 'OPENWEBUI_JWT_SECRET': secret}
    monkeypatch.setattr(sites, 'PUBLISHER', url)
    monkeypatch.setattr(sites.Config, 'get', AsyncMock(return_value=True))
    monkeypatch.setattr(sites.Tools, 'is_tool_active', AsyncMock(return_value=True))
    monkeypatch.setattr(sites.Tools, 'get_tool_valves_by_id', AsyncMock(return_value=valves))
    events = [{'revision': 'first'}, {'revision': 'second'}]
    deliver = AsyncMock(side_effect=[RuntimeError('commit failed'), ['first']])
    monkeypatch.setattr(sites, 'deliver_dataset_events', deliver)
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = SimpleNamespace(
        status=200, json=AsyncMock(return_value={'events': events})
    )
    session.post.return_value.__aenter__.return_value = SimpleNamespace(
        status=200, json=AsyncMock(return_value={'ok': True})
    )

    with pytest.raises(RuntimeError, match='commit failed'):
        asyncio.run(sites.sync_dataset_events(session))
    session.post.assert_not_called()
    asyncio.run(sites.sync_dataset_events(session))
    assert session.post.call_args.kwargs['json'] == {'revisions': ['first']}
    for method in (session.get, session.post):
        options = method.call_args.kwargs
        assert not options['allow_redirects']
        claims = jwt.decode(
            options['headers']['X-Sites-Inbox-Jwt'], secret, algorithms=['HS256'], audience='wilopo-sites-inbox'
        )
        assert claims['sub'] == 'wilopo_sites' and 'email' not in claims
    valves['PUBLISHER_URL'] = 'https://other.example.test'
    asyncio.run(sites.sync_dataset_events(session))
    assert session.get.call_count == 2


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
