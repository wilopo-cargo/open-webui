"""Resolve reminders from the employee's saved message and save only after a tap."""

import re
from datetime import datetime, timedelta
from time import time

from fastapi import Request
from open_webui.internal.db import get_async_db
from open_webui.models.chat_messages import ChatMessage
from open_webui.models.chats import WILO_MODEL_ID, Chat, Chats, _wilo_chat_id
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import get_content_from_message
from open_webui.utils.wilo import WIB, reload_wilo_chat
from open_webui.utils.wilo_reminders import (
    ActivityError,
    _check_limit,
    _check_time,
    _existing_follow_up,
    _own_activity,
    mutate_follow_ups,
)
from open_webui.utils.wilo_targets import confirm_card, tapped

_DAYS = ('Senin', 'Selasa', 'Rabu', 'Kamis', 'Jumat', 'Sabtu', 'Minggu')
_MONTHS = (
    'Januari', 'Februari', 'Maret', 'April', 'Mei', 'Juni', 'Juli', 'Agustus', 'September', 'Oktober',
    'November', 'Desember',
)
_DAY_INDEX = {name.lower(): i for i, name in enumerate(_DAYS)}
_MONTH_INDEX = {name: i for i, month in enumerate(_MONTHS, 1) for name in (month.lower(), month[:3].lower())}
_INTENT = re.compile(
    r'^(?:(?:wilo|tolong|bisa|boleh|minta|aku mau|saya mau)[ ,]+)*(?:'
    r'(?:ingatkan|ingatin|ingetin|ingetkan|remind) (?:aku|saya|gw|gue|gua|me)\b|'
    r'(?:buat(?:kan|in)?|pasang|atur|set) pengingat\b)'
)
_UNCLEAR = re.compile(
    r'\b(?:atau|antara|sekitar|kira-kira|setiap|tiap|rutin|wita|wit|utc|gmt|jam|pukul|pagi|siang|sore|malam|am|pm|'
    r'nanti|kemarin|hari ini|besok|lusa|lagi|depan|tanggal|senin|selasa|rabu|kamis|jumat|sabtu|minggu)\b|'
    r'\d[:/.+-]\d|\b\d{4}\b'
)
_TIME_QUESTION = 'Kapan aku perlu mengingatkan kamu? Sebutkan tanggal atau hari dan jam yang pasti dalam WIB.'
_PAUSED = 'Ringkasan sedang dijeda. Aku akan mengirim pengingat setelah kamu melanjutkan ringkasan.'


def reminder_turn(request, user_id, metadata):
    return bool(
        user_id and metadata.get('human') is True and metadata.get('model_id') == WILO_MODEL_ID
        and metadata.get('chat_id') == _wilo_chat_id(user_id) and metadata.get('user_message_id')
        and not any(metadata.get(key) for key in ('automation_id', 'internal', 'subagent', 'regeneration_message_id'))
        and not getattr(request.state, 'internal', False) and not getattr(request.state, 'subagent', False)
    )


def _normalize(text):
    return ' '.join(text.casefold().replace('’', "'").split())


def _asked_for_details(message):
    output = message.output or []
    calls = {
        part.get('call_id') for part in output
        if part.get('type') == 'function_call' and part.get('name') == 'create_reminder'
    }
    for part in output:
        if part.get('type') != 'function_call_output' or part.get('call_id') not in calls:
            continue
        try:
            result = JSONCodec.loads(part['output'][0]['text'])
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        if isinstance(result, dict) and result.get('status') == 'clarify':
            return True
    return False


async def _sources(db, chat_id, user_id, message_id):
    """Use only saved user text on this branch, back to the request this tool asked about."""
    sources = []
    for _ in range(3):
        message = await db.get(ChatMessage, f'{chat_id}-{message_id}')
        if not (message and message.role == 'user' and message.user_id == user_id):
            break
        if (message.meta or {}).get('internal') or not isinstance(message.content, (str, list)):
            break
        raw = get_content_from_message({'content': message.content})
        if not isinstance(raw, str):
            break
        content = _normalize(raw)
        if intent := _INTENT.match(content):
            return [*sources, (content[intent.end():], message.created_at)]
        sources.append((content, message.created_at))
        if not message.parent_id:
            break
        reply = await db.get(ChatMessage, f'{chat_id}-{message.parent_id}')
        if not (reply and reply.role == 'assistant' and reply.parent_id and _asked_for_details(reply)):
            break
        message_id = reply.parent_id
    return []


def _extract(sources, parts):
    """Every value must appear verbatim, and a clarification must use the current message."""
    remaining = [text for text, _ in sources]
    positions = {}
    for key, value in sorted(parts.items(), key=lambda pair: -len(pair[1])):
        if not (value := _normalize(value)):
            continue
        pattern = rf'(?<!\w){re.escape(value)}(?!\w)'
        if key != 'text':
            pattern = rf'(?<!\d[.:/+-]){pattern}(?![.:/+-]\d)'
        for index, text in enumerate(remaining):
            if match := re.search(pattern, text):
                remaining[index] = text[:match.start()] + ' ' + text[match.end():]
                positions[key] = index
                break
        else:
            raise ValueError
    timing_sources = {0, *(index for key, index in positions.items() if key != 'text')}
    if 0 not in positions.values() or any(_UNCLEAR.search(remaining[index]) for index in timing_sources):
        raise ValueError
    return positions


def _resolve(now, *, day, clock, after):
    if after:
        if day or clock or not (delay := re.fullmatch(r'(\d{1,6}) (menit|jam) lagi', after)):
            raise ValueError
        value, unit = delay.groups()
        return now + timedelta(minutes=int(value) * (60 if unit == 'jam' else 1))

    match = re.fullmatch(
        r'(?:(?:jam|pukul) )?(\d{1,2})(?:[:.](\d{2}))?(?: *(pagi|siang|sore|malam|am|pm))?(?: wib)?', clock
    )
    if not match:
        raise ValueError
    hour, minute, period = match.groups()
    hour, minute = int(hour), int(minute or 0)
    if period:
        if not 1 <= hour <= 12:
            raise ValueError
        afternoon = period in ('siang', 'sore', 'pm') or period == 'malam' and hour != 12
        hour = hour % 12 + 12 * afternoon

    date = now.date()
    if day in ('hari ini', 'besok', 'lusa'):
        date += timedelta(days=('hari ini', 'besok', 'lusa').index(day))
    elif relative := re.fullmatch(r'(\d{1,5}) hari lagi', day):
        date += timedelta(days=int(relative[1]))
    elif (weekday := re.fullmatch(r'(?:hari )?(\w+)(?: (ini|depan))?', day)) and weekday[1] in _DAY_INDEX:
        delta = _DAY_INDEX[weekday[1]] - date.weekday()
        date += timedelta(days=delta if weekday[2] == 'ini' else delta + 7 if weekday[2] == 'depan' else delta % 7)
    elif re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        date = datetime.fromisoformat(day).date()
    elif explicit := re.fullmatch(r'(?:(\w+),? )?(?:tanggal )?(\d{1,2}) (\w+)(?: (\d{4}))?', day):
        weekday, day_of_month, month, year = explicit.groups()
        if month not in _MONTH_INDEX:
            raise ValueError
        date = date.replace(year=int(year or date.year), month=_MONTH_INDEX[month], day=int(day_of_month))
        if weekday and _DAY_INDEX.get(weekday) != date.weekday():
            raise ValueError
    else:
        raise ValueError
    return datetime(date.year, date.month, date.day, hour, minute, tzinfo=WIB)


async def create_reminder(
    text: str = '',
    day: str = '',
    clock: str = '',
    after: str = '',
    __request__: Request = None,
    __user__: dict = None,
    __metadata__: dict = None,
    __event_call__: callable = None,
) -> dict:
    """
    Buat satu pengingat pribadi saat pengguna memintanya di chat Wilo, misalnya “ingetin gw cek laporan Jumat jam 10”.
    Salin kata-kata pengguna. Jangan menebak teks, tanggal, atau jam. Panggil juga saat ada bagian yang belum lengkap.
    Jika hasilnya clarify, tanyakan bagian yang kurang. Panggil lagi setelah pengguna menjawab, dengan bagian yang sudah jelas.
    Jika ada pilihan, waktu tidak pasti, atau zona selain WIB, tanyakan waktu yang pasti. Jangan gunakan untuk pengingat berulang.
    Kartu menampilkan tanggal dan jam WIB. Hanya tombol Simpan pada kartu yang menyimpan pengingat, termasuk saat telepon.
    Sampaikan hasilnya. Jangan meminta konfirmasi lain atau mengulang panggilan setelah dibatalkan.

    :param text: Hal yang perlu diingat, disalin dari pesan tanpa bagian waktunya. Kosong jika belum disebut.
    :param day: Kata tanggal dari pesan, seperti Jumat, Jumat depan, besok, 7 Januari 2027, atau 3 hari lagi. Kosong jika belum disebut.
    :param clock: Kata jam dari pesan, seperti jam 10 atau pukul 7 malam. Sertakan menit dan pagi/siang/sore/malam jika ada.
    :param after: Hanya untuk jeda menit atau jam, misalnya 30 menit lagi. Jangan isi day dan clock untuk jeda ini.
    """
    user_id, metadata = (__user__ or {}).get('id'), __metadata__ or {}
    if __request__ is None or not reminder_turn(__request__, user_id, metadata):
        return {'status': 'unavailable', 'message': 'Aku hanya bisa membuat pengingat dari pesanmu di chat Wilo.'}
    chat_id = metadata['chat_id']
    now = int(time())
    try:
        async with get_async_db() as db:
            chat = await db.get(Chat, chat_id)
            activity = _own_activity(chat, user_id)
            paused = chat.wilo_next_brief_at == 0
            sources = await _sources(db, chat_id, user_id, metadata['user_message_id'])
        if not sources:
            return {'status': 'unavailable', 'message': 'Minta pengingat langsung di chat, misalnya “ingatkan aku cek laporan Jumat jam 10”.'}
        text = text.strip()
        if not text or len(text) > 200:
            return {'status': 'clarify', 'message': 'Apa yang perlu aku ingatkan? Tulis dalam maksimal 200 karakter.'}
        if not after and (not day or not clock):
            question = 'Tanggal atau hari apa?' if clock else 'Jam berapa dalam WIB?' if day else _TIME_QUESTION
            return {'status': 'clarify', 'message': question}
        try:
            positions = _extract(sources, {'text': text, 'day': day, 'clock': clock, 'after': after})
            index = positions.get('after', positions.get('day', 0))
            anchor = min(sources[index][1] or now, now)
            due = _resolve(
                datetime.fromtimestamp(anchor, WIB), day=_normalize(day), clock=_normalize(clock), after=_normalize(after)
            )
            remind_at = int(due.timestamp())
        except (ValueError, OverflowError):
            return {'status': 'clarify', 'message': _TIME_QUESTION}
        _check_time(remind_at, now)
        when = f'{_DAYS[due.weekday()]}, {due.day} {_MONTHS[due.month - 1]} {due.year} pukul {due:%H.%M} WIB'
        items = activity.get('items', [])
        if item := _existing_follow_up(items, text, remind_at):
            return {
                'status': 'existing', 'id': item['id'], 'when': when, 'paused': paused,
                **({'message': _PAUSED} if paused else {}),
            }
        _check_limit(1 + sum(not item['done'] for item in items))
        if __event_call__ is None:
            return {'status': 'unavailable', 'message': 'Buka chat Wilo untuk memeriksa dan menyimpan pengingat.'}
        card = confirm_card(
            'Simpan pengingat?', f'Ingatkan kamu untuk “{" ".join(text.split())}” pada {when}.',
            ('Simpan', _PAUSED if paused else 'Aku akan mengingatkan kamu di chat pribadi.'),
            ('Batal', 'Aku tidak akan menyimpan pengingat ini.'),
        )
        if await tapped(__event_call__, card) != 'Simpan':
            return {'status': 'cancelled', 'message': 'Aku belum menyimpan pengingatnya.'}
        async with Chats._chat_transaction(chat_id) as (_, chat):
            item, changed = mutate_follow_ups(chat, user_id, {'text': text, 'remind_at': remind_at}, now=int(time()))
            paused = chat.wilo_next_brief_at == 0
            message_id = chat.current_message_id
    except ActivityError as error:
        return {'status': 'clarify' if error.status == 422 else 'not_saved', 'message': str(error)}
    if changed:
        await reload_wilo_chat(user_id, chat_id, message_id)
    return {
        'status': 'saved' if changed else 'existing', 'id': item['id'], 'when': when, 'paused': paused,
        **({'message': _PAUSED} if paused else {}),
    }
