import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError


def test_automation_prompt_goal_validation():
    from open_webui.models.automations import AutomationData

    def form(goal, **fields):
        return AutomationData.model_validate(
            {
                'triggers': [],
                'action': {'type': 'prompt', 'model_id': 'owner-model', 'prompt': 'Review records', 'goal': goal, **fields},
            }
        )

    assert form(True).action.goal is True
    assert form(False, target={'type': 'channel'}).action.goal is False
    assert form({'max_turns': 2, 'criteria': 'Retired completion criteria'}).action.goal is True
    for target in ({'type': 'channel'}, {'type': 'chat', 'new_chat': False}):
        with pytest.raises(ValidationError, match='Goal mode requires a new chat'):
            form(True, target=target)


def test_goal_automation_dispatches_bounded_owner_turns(monkeypatch):
    from open_webui.models.auths import Auths
    from open_webui.models.automations import AutomationModel
    from open_webui.socket.main import sio
    from open_webui.utils import automations as runtime

    owner = SimpleNamespace(id='owner', role='admin', settings=None)
    monkeypatch.setattr(runtime.Users, 'get_user_by_id', AsyncMock(return_value=owner))
    monkeypatch.setattr(
        Auths, 'get_auth_by_id', AsyncMock(return_value=SimpleNamespace(active=True, session_stamp='test'))
    )
    monkeypatch.setattr(runtime.Config, 'get', AsyncMock(return_value=None))
    monkeypatch.setattr(runtime, 'prompt_template', AsyncMock(return_value='Audit the records.'))
    model_catalog = AsyncMock(return_value={'owner-model': {'info': {'meta': {'toolIds': ['owner-tool']}}}})
    monkeypatch.setattr(runtime, 'get_model_overlay', model_catalog)
    monkeypatch.setattr(
        runtime.Chats,
        'get_message_by_id_and_message_id',
        AsyncMock(return_value={'content': 'Work remains.', 'done': True}),
    )
    first_chat = AsyncMock(return_value=SimpleNamespace(id='run-chat', chat={}))
    append = AsyncMock(return_value='previous-assistant')
    record_run = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(runtime, '_insert_run_chat', first_chat)
    monkeypatch.setattr(runtime, '_append_run_to_chat', append)
    monkeypatch.setattr(runtime, '_record_run', record_run)
    monkeypatch.setattr(runtime, 'publish_event', publish)
    monkeypatch.setattr(sio, 'emit', AsyncMock())

    async def complete(request, payload, *, user):
        assert user is owner
        assert request.state.automation_goal_turn is True
        assert payload['model'] == 'owner-model'
        assert payload.pop('tool_ids') == ['owner-tool']  # the next turn still has its own copy

    app = SimpleNamespace(
        state=SimpleNamespace(MODELS={'another-model': {}}, CHAT_COMPLETION_HANDLER=AsyncMock(side_effect=complete))
    )
    automation = AutomationModel(
        id='automation',
        user_id=owner.id,
        name='Audit',
        is_active=True,
        created_at=1,
        updated_at=1,
        data={
            'triggers': [],
            'action': {
                'type': 'prompt',
                'model_id': 'owner-model',
                'prompt': 'Audit the records.',
                'goal': {'criteria': 'Verify every record.', 'max_turns': 2},
            },
        },
    )
    asyncio.run(runtime.execute_automation(app, automation))
    assert model_catalog.await_args.args[1] is owner
    assert app.state.CHAT_COMPLETION_HANDLER.await_count == 20
    assert 'Verify every record.' not in first_chat.await_args.args[2]
    assert 'up to 20 turns' in first_chat.await_args.args[2]
    assert '1 turn(s) remain.' in append.await_args.args[3]
    assert record_run.await_count == 1
    assert record_run.await_args.args[2] == 'partial'
    assert record_run.await_args.kwargs['chat_id'] == 'run-chat'
    assert '20-turn limit' in record_run.await_args.kwargs['error']
    publish.assert_not_awaited()

    # Pending approval remains available in the run chat and does not trigger the next turn.
    record_run.reset_mock()
    append.reset_mock()
    app.state.CHAT_COMPLETION_HANDLER.reset_mock()
    runtime.Chats.get_message_by_id_and_message_id.return_value = {
        'done': False,
        'output': [{'type': 'function_call', 'status': 'pending', 'call_id': 'pending-call'}],
    }
    asyncio.run(runtime.execute_automation(app, automation))
    assert app.state.CHAT_COMPLETION_HANDLER.await_count == 1
    append.assert_not_awaited()
    assert record_run.await_args.args[2] == 'partial'
    assert record_run.await_args.kwargs['error'] == runtime.GOAL_PAUSED_REASON


def test_multi_schedule_preview_matches_claims(monkeypatch):
    from open_webui.utils import automations as runtime

    data = {
        'triggers': [
            {'type': 'schedule', 'rrule': 'early'},
            {'type': 'schedule', 'rrule': 'late'},
            {'type': 'schedule', 'rrule': 'spent'},
            {'type': 'webhook', 'allow_get': True},
        ]
    }
    upcoming = {'early': [10, 20, 30], 'late': [20, 30, 40, 50, 60], 'spent': []}

    async def next_runs(rrule, *, tz):
        assert tz == 'Asia/Jakarta'
        return upcoming[rrule]

    async def next_run(rrule, *, tz):
        return next(iter(await next_runs(rrule, tz=tz)), None)

    monkeypatch.setattr(runtime, 'next_n_runs_ns', next_runs)
    monkeypatch.setattr(runtime, 'next_run_ns', next_run)
    assert asyncio.run(runtime.schedule_next_run(data, tz='Asia/Jakarta')) == 10
    assert asyncio.run(runtime.schedule_next_runs(data, tz='Asia/Jakarta')) == [10, 20, 30, 40, 50]
    assert asyncio.run(runtime.schedule_next_run({'triggers': data['triggers'][-2:]}, tz='Asia/Jakarta')) is None


def test_automation_tool_sources_cannot_bypass_chat_only_mcp(monkeypatch):
    from open_webui.utils import automations as runtime

    monkeypatch.setattr(runtime, 'ERP_MCP_SERVER_ID', 'erp')
    erp = {'type': 'mcp', 'client': SimpleNamespace(server_name='erp'), 'mcp_tool_name': 'statement_reconcile'}
    allowed = {**erp, 'mcp_tool_name': 'read_status'}
    virtual = {**allowed, 'client': SimpleNamespace(server_name=None)}
    with pytest.raises(ValueError, match='current-turn CSV'):
        asyncio.run(runtime.get_automation_tools('await call_tool("erp.statement_reconcile", {})', {'hash': erp}, []))
    with pytest.raises(ValueError, match='No tool'):
        asyncio.run(runtime.get_automation_tools('await call_tool("None.read_status", {})', {'hash': virtual}, []))
    tools = asyncio.run(runtime.get_automation_tools('await call_tool("erp.read_status", {})', {'hash': allowed}, []))
    assert tools[0]['source'] == {'type': 'mcp', 'server_id': 'erp', 'name': 'read_status'}


def test_automation_schedule_persistence(monkeypatch, tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from open_webui.models import automations
    from open_webui.models.users import User
    from open_webui.utils import automations as runtime

    async def check():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "automations.db"}')
        session = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(automations, 'get_async_db_context', lambda db=None: session())
        next_run = AsyncMock(return_value=200)
        monkeypatch.setattr(runtime, 'schedule_next_run', next_run)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(
                    lambda db: automations.Automation.metadata.create_all(
                        db, tables=[automations.Automation.__table__, User.__table__]
                    )
                )
            async with session() as db:
                db.add(User(
                    id='owner', name='Owner', email='owner@example.test', role='user', timezone='Asia/Jakarta',
                    last_active_at=1, created_at=1, updated_at=1,
                ))
                await db.commit()

            form = automations.AutomationForm.model_validate({
                'name': 'Scheduled goal',
                'data': {
                    'action': {'type': 'prompt', 'model_id': 'owner-model', 'prompt': 'Audit', 'goal': True},
                    'triggers': [{'type': 'schedule', 'rrule': 'rule'}, {'type': 'webhook', 'allow_get': True}],
                },
                'is_active': False,
            })
            stored = await automations.Automations.insert('owner', form, 100)
            assert stored.next_run_at is None
            started = await automations.Automations.toggle(stored.id, 100)
            assert started.next_run_at == 100
            form.is_active = True
            edited = await automations.Automations.update_by_id(stored.id, form, 200)
            assert edited.next_run_at == 100  # changing only the name/goal doesn't lose a due run
            assert edited.data['triggers'][1]['token'] == stored.data['triggers'][1]['token']
            assert edited.data['action']['goal'] is True
            (claimed,) = await automations.Automations.claim_due(100)
            assert claimed.next_run_at == 200
            next_run.assert_awaited_once_with(edited.data, tz='Asia/Jakarta')
            assert await automations.Automations.claim_due(100) == []
        finally:
            await engine.dispose()

    asyncio.run(check())
