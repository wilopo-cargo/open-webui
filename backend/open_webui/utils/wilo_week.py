"""What a leader reads on Monday: last week's scores, what is still late and what blocks the teams."""

import logging
from collections import Counter
from datetime import datetime

from open_webui.utils.wilo import WIB, literal_text
from open_webui.utils.wilo_blockers import blockers_view
from open_webui.utils.wilo_insights import PROCESSES, insights_for
from open_webui.utils.wilo_numbers import numbers_week
from open_webui.utils.wilo_summary import week_note
from open_webui.utils.wilo_targets import DAY, MONTHS, percent, tally, teams_led

log = logging.getLogger(__name__)

_BLOCKERS_READ = 20


def _priorities(insights: dict, teams: dict) -> list[str]:
    """Safe to keep in chat: no free text from reports, work titles, names of people or links."""
    lines = []
    for decision in insights['decisions'][:1]:
        # The daily brief already lists routine replies. Highlight only a reason to start here.
        if decision['kind'] == 'number':
            lines.append(f'Tinjau usulan target perusahaan ({decision["age"]}).')
        elif decision['why']:
            lines.append(f'Jawab kendala ini dulu ({decision["age"]}). {decision["why"]}')
    for pattern in insights['patterns'][:1]:
        topic = f' soal {pattern["topic"]}' if pattern['topic'] in PROCESSES else ''
        divisions = ', '.join(literal_text(teams[key].name) for key in pattern['division_ids'])
        where = f' ({divisions})' if divisions else ''
        lines.append(' '.join(filter(None, (
            f'{len(pattern["blocker_ids"])} laporan mirip{topic}{where}.',
            pattern['related'], pattern['trend'], pattern['step'],
        ))))
    for risk in insights['risks'][:1]:
        name = literal_text(teams[risk['team_id']].name)
        lines.append(f'{name}: {risk["summary"]} {risk["step"]}')
    return lines


async def week_summary(user_id: str, blockers: list[dict], now: datetime) -> tuple[str, dict | None] | None:
    """The lines, counted by code, and the facts for Wilo's note when something needs attention.

    None for someone who leads no team, and when nothing happened.
    """
    if not (led := await teams_led(user_id, now)):
        return None
    sunday = now.date() - DAY * (now.weekday() + 1)
    lines, teams, attention = [], [], False
    for team_id in led.teams:
        if not (span := led.company.span(team_id, sunday)):
            continue
        target, first, last = span
        cases, monthly = led.inside(team_id), target.period == 'month'
        score, before = tally(cases, first, last), led.company.span(team_id, first - DAY)
        past = tally(cases, *before[1:]) if before else None
        reached, earlier = percent(score), percent(past) if past else None
        still_late = sum(case.state == 'late' and case.item.status == 'open' for case in cases)
        if not still_late and not any(score.values()):
            continue
        name, month = led.company.teams[team_id].name, f'bulan {MONTHS[first.month - 1]}'
        left_out = f', {past["excluded"]} tidak dihitung' if past and past['excluded'] else ''
        lines.append(f'- {literal_text(name)}: ' + ' '.join(filter(None, (
            'belum ada yang jatuh tempo.' if not any(score.values()) else
            reached is not None and
            f'{score["on_time"]} dari {score["on_time"] + score["late"]} tepat waktu{f" di {month}" if monthly else ""} '
            f'({reached}%), targetnya {target.goal}%.',
            score['unknown'] and f'{score["unknown"]} belum pasti.',
            score['excluded'] and f'{score["excluded"]} tidak dihitung.',
            earlier is not None and
            f'{"Bulan" if before[0].period == "month" else "Minggu"} sebelumnya {earlier}%{left_out}.',
            still_late and f'{still_late} masih lewat batas.',
        ))))
        attention |= bool(still_late) or (reached is not None and reached < target.goal)
        teams.append({
            'team': name, 'period': month if monthly else 'minggu lalu', **score, 'percent_on_time': reached,
            'goal_percent': target.goal, 'percent_the_period_before': earlier, 'still_late_now': still_late,
        })
    company, numbers, missed = await numbers_week(user_id, sunday, now)
    lines += [f'- {line}' for line in numbers]
    priorities = _priorities(await insights_for(user_id, led, blockers, now), led.company.teams)
    blockers = [row for row in blockers if row['open'] and not row['mine']]
    parts = ['Target perusahaan:\n\n' + '\n'.join(f'- {line}' for line in company)] if company else []
    if lines:
        parts.append('Minggu lalu di tim kamu:\n\n' + '\n'.join(lines))
    if not parts and not blockers and not priorities:
        return None
    if blockers:
        causes = Counter(row['reason'] for row in blockers).most_common()
        parts.append(
            f'Hambatan yang masih terbuka: {", ".join(f"{literal_text(reason)} ({count})" for reason, count in causes)}. '
            'Isinya ada di Aktivitas.'
        )
    if priorities:
        parts.append('Cek dulu di Aktivitas, bagian Tim saya:\n\n' + '\n'.join(f'- {line}' for line in priorities))
    # Division heads also read what other divisions share, but the note is about what they can act on.
    theirs = [row for row in blockers if row['may_answer']]
    facts = {
        'teams': teams,
        'missed_numbers': missed,
        'blockers': [
            {
                'reason': row['reason'], 'text': row['text'], 'answered': row['status'] == 'confirmed',
                'days_open': (now.date() - datetime.fromtimestamp(row['shared_at'], WIB).date()).days,
            }
            for row in theirs[:_BLOCKERS_READ]
        ],
    }
    return '\n\n'.join(parts), facts if theirs or attention or missed else None


async def _read_week(user_id: str, now: datetime) -> tuple[str, dict | None] | None:
    """The summary as this person may read it right now. None while blockers are switched off."""
    if (view := await blockers_view(user_id)) is None:
        return None
    return await week_summary(user_id, view['rows'], now) or ('', None)


async def week_brief(request, user, chat_id: str, now: datetime, activity: dict) -> str | None:
    """The summary once a week: on Monday, or in the first brief after it. Remembers in activity that it was given."""
    monday = (now.date() - DAY * now.weekday()).isoformat()
    if activity.get('week') == monday:
        return None
    note = None
    try:
        week = await _read_week(user.id, now)
        if week and week[1]:
            note = await week_note(request, user, chat_id, week[1])
            # The model can take a while. This leader may have lost the team by now, or a blocker may have ended.
            if (again := await _read_week(user.id, now)) != week:
                week, note = again, None
    except Exception:
        log.warning('Wilo week summary failed')
        return None
    if week is None:
        return None  # Switched off. The first brief after it is switched on has the summary.
    activity['week'] = monday
    lines = week[0]
    return f'{lines}\n\nCatatan Wilo: {note}' if note else lines or None
