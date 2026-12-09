import json

import pytest
from pydantic import ValidationError

from open_webui.utils.automation_goals import (
    GOAL_CHECKPOINT_INSTRUCTIONS,
    GOAL_MAX_TURNS,
    GOAL_PAUSED_REASON,
    GOAL_SIGN_IN_REASON,
    GoalRequest,
    goal_mode_instructions,
    goal_reply_decision,
    parse_goal_checkpoint,
)


def test_goal_checkpoint_protocol():
    def reply(**changes):
        checkpoint = {
            'inventory_complete': True,
            'inventory_evidence': 'Listed all records through the last page',
            'items': {},
            'next_step': '',
            **changes,
        }
        return f'Report\n\n```goal-checkpoint\n{json.dumps(checkpoint)}\n```'

    checked = {'status': 'checked', 'note': 'Verified record A'}
    pending = {'status': 'pending', 'note': 'Resume at page 4, cursor: `004:x`'}
    blocked = {'status': 'blocked', 'note': 'Record B requires owner access'}
    discovered = {'A': checked, 'B': pending}
    early_final = reply(items=discovered, next_step='Resume record B')
    assert parse_goal_checkpoint('Nothing left to do.', None) is None
    assert parse_goal_checkpoint(early_final.split('\n\n', 1)[1], None) is None
    assert parse_goal_checkpoint(f'{early_final}\nNot actually the end.', None) is None
    assert parse_goal_checkpoint(f'Report\n````markdown\n{early_final}', None) is None
    assert parse_goal_checkpoint(reply(items=discovered), None) is None

    initial = parse_goal_checkpoint(
        reply(inventory_complete=False, inventory_evidence='', items={'A': checked}, next_step='Find more records'),
        None,
    )
    assert initial is not None and not initial.complete and not initial.blocked
    assert parse_goal_checkpoint(reply(items={'B': checked}), initial) is None

    progress = parse_goal_checkpoint(early_final, initial)
    assert progress is not None and not progress.complete and not progress.blocked
    assert parse_goal_checkpoint(early_final.replace('```goal-checkpoint', '```automation-goal', 1), initial) == progress
    assert progress.items['B'].note == pending['note']
    assert parse_goal_checkpoint(reply(items={'A': checked}), progress) is None
    assert parse_goal_checkpoint(reply(items={**discovered, 'C': checked}, next_step='Resume B'), progress) is None
    assert parse_goal_checkpoint(reply(items={'A': pending, 'B': checked}, next_step='Recheck A'), progress) is None
    assert parse_goal_checkpoint(
        reply(inventory_complete=False, items=discovered, next_step='Resume scanning'), progress
    ) is None

    waiting = parse_goal_checkpoint(reply(items=discovered, needs_user=True), progress)
    assert waiting is not None and waiting.needs_user and not waiting.complete
    assert parse_goal_checkpoint(early_final, waiting) is None
    regressed_wait = reply(items={'B': pending}, needs_user=True)
    assert parse_goal_checkpoint(regressed_wait, progress) is None
    assert goal_reply_decision(regressed_wait, progress.model_dump(), 2) == {
        'status': 'waiting',
        'reason': 'Goal run needs user input.',
        'checkpoint': progress.model_dump(),
        'prompt': None,
    }

    final_items = {'A': checked, 'B': {'status': 'checked', 'note': 'Verified B at page 4'}}
    final_reply = reply(items=final_items)
    final = parse_goal_checkpoint(f'{early_final}\n\n{final_reply}\n', progress)
    assert final is not None and final.complete and not final.blocked
    assert json.loads(final.model_dump_json()) == {
        'inventory_complete': True,
        'inventory_evidence': 'Listed all records through the last page',
        'items': final_items,
        'next_step': '',
        'needs_user': False,
    }

    terminal = parse_goal_checkpoint(reply(items={'A': checked, 'B': blocked}), progress)
    assert terminal is not None and terminal.blocked and not terminal.complete
    assert terminal.items['B'].note == blocked['note']
    nonterminal = parse_goal_checkpoint(reply(items={'A': pending, 'B': blocked}, next_step='Resume A'), None)
    assert nonterminal is not None and not nonterminal.blocked and not nonterminal.complete

    empty = parse_goal_checkpoint(reply(), None)
    assert empty is not None and empty.complete and not empty.blocked
    waiting_empty = parse_goal_checkpoint(reply(needs_user=True), empty)
    assert waiting_empty is not None and waiting_empty.needs_user and not waiting_empty.complete
    assert parse_goal_checkpoint(reply(items={'A': checked}), empty) is None
    assert parse_goal_checkpoint(reply(inventory_evidence='   '), None) is None

    for malformed in (
        reply(inventory_complete=1),
        reply(needs_user=1),
        reply(items=[]),
        reply(items={'A': {'status': 'checked', 'note': ' ', 'extra': True}}),
        reply(items={'': checked}),
        reply(items={'A': {'status': 'checked', 'note': '\ud800'}}),
        reply(complete=True),
        reply().replace('"items": {}', '"items": {}, "items": {}'),
    ):
        assert parse_goal_checkpoint(malformed, None) is None


def test_goal_turn_decisions():
    checkpoint = {
        'inventory_complete': True,
        'inventory_evidence': 'Listed record A',
        'items': {'A': {'status': 'pending', 'note': 'Resume from row 4'}},
        'next_step': 'Verify record A',
        'needs_user': False,
    }
    reply = f'Report\n\n```goal-checkpoint\n{json.dumps(checkpoint)}\n```'
    decision = goal_reply_decision(reply, None, 1)
    assert decision['status'] == 'continue'
    assert decision['reason'] is None
    assert decision['checkpoint'] == checkpoint
    assert decision['prompt'].startswith('Continue the original goal. 19 turn(s) remain. ')
    opening, data, closing = decision['prompt'].splitlines()[-3:]
    assert (opening, closing) == ('```goal-checkpoint', '```')
    assert json.loads(data) == checkpoint
    assert GoalRequest.model_validate({'turn': 2, 'checkpoint': decision['checkpoint']}).model_dump() == {
        'turn': 2,
        'checkpoint': checkpoint,
    }

    retry = goal_reply_decision('No checkpoint', checkpoint, 2, automation=True)
    assert retry['checkpoint'] == checkpoint
    assert retry['prompt'].startswith('Continue the original automation goal. 18 turn(s) remain. ')
    assert 'The previous reply did not contain a valid checkpoint.' in retry['prompt']
    assert goal_mode_instructions() == (
        '## Goal mode\nTreat the task above as the goal. Work across turns until it is done.\n\n'
        f'{GOAL_CHECKPOINT_INSTRUCTIONS}\nYou have up to {GOAL_MAX_TURNS} turns for this run.'
    )
    assert goal_mode_instructions(2).endswith('This is turn 2. 18 turn(s) remain after this reply.')

    waiting = {**checkpoint, 'needs_user': True, 'next_step': 'Provide the record ID.'}
    waiting_reply = f'Report\n\n```goal-checkpoint\n{json.dumps(waiting)}\n```'
    assert goal_reply_decision(waiting_reply, checkpoint, 2, automation=True) == {
        'status': 'waiting',
        'reason': 'Goal run needs user input. Provide the record ID.',
        'checkpoint': waiting,
        'prompt': None,
    }

    at_limit = goal_reply_decision(reply, checkpoint, GOAL_MAX_TURNS)
    assert at_limit['status'] == 'partial'
    assert at_limit['reason'] == 'Goal run reached its 20-turn limit without verifying completion.'
    assert at_limit['prompt'] is None
    for reason in (GOAL_PAUSED_REASON, GOAL_SIGN_IN_REASON):
        assert goal_reply_decision(reply, checkpoint, 2, pause_reason=reason) == {
            'status': 'partial',
            'reason': reason,
            'checkpoint': checkpoint,
            'prompt': None,
        }

    completed = {**checkpoint, 'items': {'A': {'status': 'checked', 'note': 'Verified row 4'}}, 'next_step': ''}
    reply = f'Report\n\n```goal-checkpoint\n{json.dumps(completed)}\n```'
    assert goal_reply_decision(reply, checkpoint, GOAL_MAX_TURNS) == {
        'status': 'complete',
        'reason': None,
        'checkpoint': completed,
        'prompt': None,
    }


def test_goal_request_rejects_invalid_turns_and_checkpoints():
    assert GoalRequest.model_validate({'turn': 1, 'checkpoint': None}).checkpoint is None
    for invalid in (
        None,
        True,
        {},
        {'turn': 1},
        {'turn': True, 'checkpoint': None},
        {'turn': '1', 'checkpoint': None},
        {'turn': 1.0, 'checkpoint': None},
        {'turn': 0, 'checkpoint': None},
        {'turn': GOAL_MAX_TURNS + 1, 'checkpoint': None},
        {'turn': 2, 'checkpoint': []},
        {'turn': 2, 'checkpoint': {'inventory_complete': True, 'inventory_evidence': '', 'items': {}, 'next_step': ''}},
    ):
        with pytest.raises(ValidationError):
            GoalRequest.model_validate(invalid)
