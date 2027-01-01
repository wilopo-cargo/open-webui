"""Leaders' next decisions, recurring reports and the work behind a target. No chat or draft input."""

import re
from collections import Counter, defaultdict
from datetime import datetime
from unicodedata import normalize

from sqlalchemy import select

from open_webui.internal.db import get_async_db
from open_webui.models.wilo import WiloBlocker
from open_webui.utils.wilo_blockers import BlockerError, shareable
from open_webui.utils.wilo_sources import SHOWN_SECONDS
from open_webui.utils.wilo_targets import DAY, TASK_URL, Led, age_text, percent, tally

_LIMIT = 3
# Use the reported cause, not a common task title or the reason selected in the form.
_SKIP = frozenset((
    'ada aku akan atau belum bisa buat butuh dan dari dengan dulu harus hasil ini itu jadi kami karena kendala '
    'lagi masih mau minta mohon perlu proses saya sedang sudah tapi telat terlambat tertunda tidak tim tolong tunggu '
    'untuk yang sekarang masuk dikirim sampai macet sejak hari kemarin lain pihak kurang'
).split())
# These process names can also go in a permanent brief. Other matching phrases stay in the live view.
PROCESSES = {'ukur ulang', 'revisi invoice', 'bukti transfer', 'packing list', 'surat jalan', 'ubah marking'}


def _words(text: str) -> str:
    text = normalize('NFKC', text).casefold()
    text = re.sub(r'\S*(?:@|://|www\.)\S*', ' ', text)
    text = re.sub(
        r'\b(?:re[- ]?measure(?:ment)?|(?:pengukuran|mengukur|diukur|ukur)(?: barang)?[ -](?:ulang|lagi|kembali))\b',
        'ukur ulang', text,
    )
    text = re.sub(r'\b(?:tagihan|faktur|inv)\b', 'invoice', text)
    return re.sub(
        r'\b(?:perubahan|ubah|diubah|koreksi|revisi|direvisi) (invoice|marking)\b',
        lambda m: 'revisi invoice' if m[1] == 'invoice' else 'ubah marking', text,
    )


def _phrases(text: str) -> set[tuple[str, bool]]:
    # The same object can be late in one report and incorrect in another. Don't pool them.
    cause = re.split(r'\b(?:karena|akibat|sebab|tapi|namun|terkendala)\b', _words(text))[-1]
    cause = re.split(r'\b(?:menunggu|nunggu|tunggu|menanti)\b', cause)[-1]
    cause = re.split(r'\b(?:sehingga|akibatnya|supaya|agar|sebelum|untuk|baru bisa)\b', cause)[0]
    incorrect = bool(re.search(r'\b(?:salah|keliru|berbeda|rusak|tidak (?:cocok|sesuai))\b', cause))
    words = re.findall(r'\w+', cause)
    return {
        (f'{a} {b}', incorrect) for a, b in zip(words, words[1:])
        if a != b and a not in _SKIP and b not in _SKIP and re.fullmatch(r'[a-z]{3,32} [a-z]{3,32}', f'{a} {b}')
    }


async def _patterns(led: Led, rows: list[dict], now: datetime) -> list[dict]:
    by_phrase = defaultdict(list)
    for row in rows:
        for phrase in _phrases(row['text']):
            by_phrase[phrase].append(row)
    repeated = {key: group for key, group in by_phrase.items() if len(group) > 1}
    if not repeated:
        return []

    # The public blocker view has display names, which are neither unique nor a grant to see a person's team.
    # Resolve only these already readable reports and only inside the leader's own roster.
    ids = {row['id'] for group in repeated.values() for row in group}
    async with get_async_db() as db:
        divisions = {
            key: led.company.division(author) for key, author in await db.execute(
                select(WiloBlocker.id, WiloBlocker.author_id)
                .where(WiloBlocker.id.in_(ids), WiloBlocker.author_id.in_(led.names))
            )
        }

    def teams(group):
        return sorted({division for row in group if (division := divisions.get(row['id'])) in led.teams})

    def rank(key):
        group = repeated[key]
        return -len(teams(group)), -sum(row['open'] for row in group), -len(group), key[0] not in PROCESSES, key

    result, used = [], set()
    for phrase in sorted(repeated, key=rank):
        # Never join two unrelated reports by way of one mentioning both problems.
        group = [row for row in repeated[phrase] if row['id'] not in used]
        key, incorrect = phrase
        if len(group) < 2:
            continue
        used.update(row['id'] for row in group)
        group.sort(key=lambda row: (not row['open'], row['shared_at'], row['id']))
        open_count = sum(row['open'] for row in group)
        # Ended reports disappear after seven days. Only compare two complete, equally visible windows.
        recent = (now - 3 * DAY).timestamp()
        prior = (now - 6 * DAY).timestamp()
        current = sum(row['shared_at'] >= recent for row in group)
        earlier = sum(prior <= row['shared_at'] < recent for row in group)
        effects = Counter()
        for row in group:
            report = _words(row['text'] + ' ' + (row['title'] or ''))
            effects.update(phrase for phrase in PROCESSES if phrase != key and phrase in report)
        related = min(effects, key=lambda name: (-effects[name], name)) if effects else None
        if related and key in PROCESSES:
            issue = f'ada kesalahan pada {key}' if incorrect else f'{key} terlambat'
            step = f'Cek apakah {issue} dan ikut menunda {related}. Sepakati batas waktunya dengan tim.'
        else:
            step = 'Bandingkan laporannya. Tanyakan ke tim apakah penyebabnya sama.'
        trend = f'{current} laporan dalam 3 hari terakhir, {earlier} dalam 3 hari sebelumnya.'
        if open_count:
            trend += f' {open_count} masih terbuka. Yang paling lama {age_text(group[0]["shared_at"], now)}.'
        else:
            trend += ' Semua sudah ditutup.'
        result.append({
            'topic': key, 'division_ids': teams(group), 'trend': trend, 'step': step,
            'related': f'{effects[related]} laporan menyebut {related}.' if related else None,
            'blocker_ids': [row['id'] for row in group],
        })
        if len(result) == _LIMIT:
            break
    return result


def _upcoming(case, employee) -> dict:
    # Not yet in teams_view's late/settled lists. Expose only the fields needed to open this request in V3.
    item = case.item
    try:
        title = shareable(item.title, '') if '@' not in item.title else None
    except BlockerError:
        title = None
    return {
        'id': item.id, 'title': title or 'Permintaan di V3', 'due': case.due.isoformat(),
        'url': TASK_URL.format(item.source_key.partition(':')[2]), 'checked_at': employee.checked_at,
    }


def _risks(led: Led, now: datetime, blocked: dict) -> tuple[list[dict], set[str], int]:
    today, at = now.date(), now.timestamp()
    soon = led.company.after(today, 1)
    by_team, spans, uncertain = defaultdict(list), {}, 0
    # One home per case. A parent score includes its children; it is not another occurrence of the work.
    for owner, cases in led.cases.items():
        if not cases:
            continue
        employee, home = led.employees.get(owner), led.homes[owner]
        if home not in spans:
            spans[home] = led.company.span(home, today)
        if not (span := spans[home]):
            continue
        for case in cases:
            item = case.item
            if not span[1] <= case.due <= span[2] or case.state in ('excluded', 'on_time'):
                continue
            if item.status == 'open' and (
                case.state == 'unknown' or not employee or not employee.started_at or employee.refused_at is not None
                or not employee.checked_at or not at - SHOWN_SECONDS < employee.checked_at <= at
                or not at - SHOWN_SECONDS < item.last_seen_at <= at or item.first_seen_at > at
            ):
                uncertain += 1
                continue
            if case.state == 'late' or case.due <= soon or item.id in blocked:
                by_team[home].append(case)

    risks, affected = [], set()
    for home, cases in by_team.items():
        target, start, end = spans[home]
        score = tally(led.inside(home), start, end)
        reached = percent(score)
        waiting = sum(case.state == 'waiting' for case in cases)
        # A scenario, never a prediction. No denominator means there is no current percentage to display.
        if percent({**score, 'late': score['late'] + waiting}) >= target.goal:
            continue
        below = reached is not None and reached < target.goal
        if below:
            summary = f'Sementara ini {reached}% tepat waktu, di bawah target {target.goal}%.'
        else:
            summary = f'Kalau {waiting} permintaan ini terlambat, skor bisa di bawah target {target.goal}%.'
        if score['unknown']:
            summary += f' {score["unknown"]} belum pasti.'
        cases.sort(key=lambda c: (c.item.status != 'open', c.due, c.item.id not in blocked, c.item.id))
        affected.update(case.item.id for case in cases)
        first = cases[0]
        if first.item.status == 'done':
            step = 'Cek penyebab keterlambatan sebelum permintaan berikutnya masuk.'
        elif first.state == 'late':
            step = 'Minta kepastian waktu selesai untuk permintaan yang paling lama lewat batas.'
        else:
            step = 'Pastikan tim bisa menyelesaikan permintaan sebelum batasnya.'
        examples = []
        for case in cases[:_LIMIT]:
            example = (
                _upcoming(case, led.employees[case.item.user_id]) if case.state == 'waiting' else {'id': case.item.id}
            )
            if case.item.id in blocked:
                example['blocker_id'] = blocked[case.item.id]
            examples.append(example)
        risks.append({
            'team_id': home, 'summary': summary, 'step': step, 'examples': examples,
            'count': len(cases), 'below': below, 'due': first.due.isoformat(), 'open': first.item.status == 'open',
        })
    risks.sort(key=lambda risk: (not risk['open'], not risk['below'], risk['due'], risk['team_id']))
    return risks[:_LIMIT], affected, uncertain


async def insights_for(user_id: str, led: Led, blockers: list[dict], now: datetime) -> dict:
    # One report per request even if it was closed and shared again. Keep standalone reports separate.
    latest = {}
    at = now.timestamp()
    for row in blockers:
        if row['mine'] or row['shared_at'] > at:
            continue
        key = row['item_id'] or row['id']
        old = latest.get(key)
        if not old or (row['open'], row['shared_at']) > (old['open'], old['shared_at']):
            latest[key] = row
    if latest:
        for items in led.items.values():
            for item in items:
                if item.excluded_by:
                    latest.pop(item.id, None)
    rows = [
        row for row in latest.values()
        if row['open'] or row['status'] == 'resolved' and row['answered_by']
    ]
    patterns = await _patterns(led, rows, now)
    blocked = {row['item_id']: row['id'] for row in rows if row['item_id'] and row['open']}
    risks, affected, uncertain = _risks(led, now, blocked)
    repeated = {key for pattern in patterns for key in pattern['blocker_ids']}
    queue = []
    for row in rows:
        if not (row['open'] and row['status'] == 'shared' and row['may_answer']):
            continue
        at_risk, repeats = row['item_id'] in affected, row['id'] in repeated
        cause = (
            'Batas jawaban sudah lewat.' if row['late'] else
            'Terkait target yang berisiko.' if at_risk else
            'Ada laporan serupa.' if repeats else ''
        )
        queue.append((not row['late'], not at_risk, not repeats, row['shared_at'], 'blocker', row['id'], cause))
    if led.company.leads(user_id, led.company.top):
        for number in led.company.numbers:
            if not number.confirmed_by and number.team_id == led.company.top and number.set_at <= at:
                queue.append((True, True, True, number.set_at, 'number', number.id, 'Usulan target perusahaan.'))
    decisions = [
        {'kind': kind, 'id': key, 'age': age_text(at, now), 'why': cause}
        for *_, at, kind, key, cause in sorted(queue)[:_LIMIT]
    ]
    return {'patterns': patterns, 'risks': risks, 'decisions': decisions, 'unverified': uncertain}
