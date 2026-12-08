import json

from open_webui.utils.automation_goals import parse_goal_checkpoint


def test_goal_checkpoint_protocol():
    def reply(**changes):
        checkpoint = {
            'inventory_complete': True,
            'inventory_evidence': 'Listed all records through the last page',
            'items': {},
            'next_step': '',
            **changes,
        }
        return f'Report\n\n```automation-goal\n{json.dumps(checkpoint)}\n```'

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
    assert progress.items['B'].note == pending['note']
    assert parse_goal_checkpoint(reply(items={'A': checked}), progress) is None
    assert parse_goal_checkpoint(reply(items={**discovered, 'C': checked}, next_step='Resume B'), progress) is None
    assert parse_goal_checkpoint(reply(items={'A': pending, 'B': checked}, next_step='Recheck A'), progress) is None
    assert parse_goal_checkpoint(
        reply(inventory_complete=False, items=discovered, next_step='Resume scanning'), progress
    ) is None

    final_items = {'A': checked, 'B': {'status': 'checked', 'note': 'Verified B at page 4'}}
    final_reply = reply(items=final_items)
    final = parse_goal_checkpoint(f'{early_final}\n\n{final_reply}\n', progress)
    assert final is not None and final.complete and not final.blocked
    assert json.loads(final.model_dump_json()) == {
        'inventory_complete': True,
        'inventory_evidence': 'Listed all records through the last page',
        'items': final_items,
        'next_step': '',
    }

    terminal = parse_goal_checkpoint(reply(items={'A': checked, 'B': blocked}), progress)
    assert terminal is not None and terminal.blocked and not terminal.complete
    assert terminal.items['B'].note == blocked['note']
    nonterminal = parse_goal_checkpoint(reply(items={'A': pending, 'B': blocked}, next_step='Resume A'), None)
    assert nonterminal is not None and not nonterminal.blocked and not nonterminal.complete

    empty = parse_goal_checkpoint(reply(), None)
    assert empty is not None and empty.complete and not empty.blocked
    assert parse_goal_checkpoint(reply(items={'A': checked}), empty) is None
    assert parse_goal_checkpoint(reply(inventory_evidence='   '), None) is None

    for malformed in (
        reply(inventory_complete=1),
        reply(items=[]),
        reply(items={'A': {'status': 'checked', 'note': ' ', 'extra': True}}),
        reply(items={'': checked}),
        reply(items={'A': {'status': 'checked', 'note': '\ud800'}}),
        reply(complete=True),
        reply().replace('"items": {}', '"items": {}, "items": {}'),
    ):
        assert parse_goal_checkpoint(malformed, None) is None
