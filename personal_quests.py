"""Weekly personal quests and their idempotent card rewards."""
import json
import logging
import math
import random
import re
import time
import uuid
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from statistics import mean, median

import requests

from card_exchange import button, menu, rarity_key
from native_storage import stats_get
from native_treasury import PREFIX, count, valid_id
from sheets_api import _session, current_week, read_stats_history, recent_period_weights
from website_store import ARTIFACTS_ID, Busy, Sheets, Uncertain, append, stamp, update

TAB = '_PersonalQuests'
MAX_DIFFICULTY_CHANGES = 2
REWARD_COUNT = 3
# Finalizing a quest and marking its notification can use six Sheets writes.
# Leave write quota for incoming reports while closing a full week's quests.
QUEST_CLOSE_INTERVAL = 12
HEMSTITCH_MICE = 110
RANGE = f"'{TAB}'!A2:B"
LEVELS = {'E': ('Лёгкий', 2, 'обычный'), 'M': ('Средний', 5, 'необычный'),
          'H': ('Сложный', 10, 'редкий')}
CATALOG = json.loads(Path(__file__).with_name('personal_quest_catalog.json').read_text(encoding='utf-8'))
HONESTY = ('ПРОТОКОЛ ЧЕСТНОГО ПРИКЛЮЧЕНИЯ! Перед принятием внеси в отчёт всех уже вышитых мышек. '
           'Квест предназначен для новых подвигов. Я тебе доверяю!')


def mouse_count(value):
    last_two = int(value) % 100
    last_digit = last_two % 10
    if value != int(value):
        noun = 'мыши'
    elif 11 <= last_two <= 14:
        noun = 'мышей'
    elif last_digit == 1:
        noun = 'мышь'
    elif 2 <= last_digit <= 4:
        noun = 'мыши'
    else:
        noun = 'мышей'
    return f'{value:g} {noun}'


def report_for(week, name):
    reports = [row for row in week.get('records', [])
               if row.get('factEntered') and row['name'].casefold() == name.casefold()]
    if len(reports) > 1:
        raise ValueError('В статистике несколько отчётов с твоим именем. Нужна проверка организатора.')
    return reports[0] if reports else None


def fact_for(week, name):
    report = report_for(week, name)
    return report['fact'] if report else None


def fact_history(snapshot, name):
    current = date.fromisoformat(snapshot['currentWeek']['start'])
    weights = recent_period_weights(current)
    return {week['weekStart']: report['fact'] for week in snapshot['weeks']
            if week['weekStart'] in weights
            if (report := report_for(week, name)) is not None}


def calculate(snapshot, name, hemstitch_week=None):
    current = snapshot['currentWeek']['start']
    history = fact_history(snapshot, name)
    if hemstitch_week is not None:
        if history.get(hemstitch_week, 0) < HEMSTITCH_MICE:
            raise ValueError('В выбранной неделе нет 110 мышей для этой поправки.')
        history[hemstitch_week] -= HEMSTITCH_MICE
    current_record = next((w for w in snapshot['weeks'] if w['weekStart'] == current), {})
    fact = fact_for(current_record, name) or 0
    weights = recent_period_weights(date.fromisoformat(current))
    facts = [total / size for start, total in history.items()
             for slots, size in (weights[start],) for _ in range(slots)]
    if len(facts) < 2:
        return None, fact
    return math.ceil((mean(facts) + median(facts)) / 2), fact


def difficulty_target(quest, level):
    base = quest['target'] - LEVELS[quest['level']][1]
    return base + LEVELS[level][1]


def rows(api):
    if TAB not in api.tabs(ARTIFACTS_ID):
        return []
    return [(index, row[0], json.loads(row[1])) for index, row in
            enumerate(api.values(ARTIFACTS_ID, [RANGE])[0], 1) if len(row) >= 2 and row[0]]


def encoded(quest):
    return json.dumps(quest, ensure_ascii=False)


def choose_story(level, recent):
    choices = [key for key in CATALOG if key.startswith(level)]
    return random.choice([key for key in choices if key not in recent] or choices)


def save_choice(peer, week, payload, name, reference_fact, fact):
    key = f"{peer}:{week['start']}"
    with _session(write=True) as session:
        api = Sheets(session)
        with api.locked(ARTIFACTS_ID):
            if current_week()['start'] != week['start']:
                raise ValueError('Игровая неделя уже сменилась. Открой «Квест» заново.')
            records = rows(api)
            found = next(((index, q) for index, ident, q in records if ident == key), None)
            existing = found[1] if found else None
            if payload['pq'] == 'change':
                if not existing or existing['status'] != 'active':
                    raise ValueError('Активного квеста нет.')
                used = existing.get('difficulty_changes', 0)
                attempt = payload.get('attempt')
                level = payload.get('level')
                if (attempt == used - 1 and existing.get('last_difficulty_change')
                        == payload.get('change_id') and level == existing['level']):
                    return existing
                if attempt != used or used >= MAX_DIFFICULTY_CHANGES:
                    raise ValueError('Кнопка устарела или использованы обе смены сложности.')
                if level not in LEVELS or level == existing['level']:
                    raise ValueError('Выбери другую сложность.')
                target = difficulty_target(existing, level)
                if payload.get('target') != target:
                    raise ValueError('Цель изменилась. Открой «Квест» заново.')
                existing.update(level=level, target=target, difficulty_changes=used + 1,
                                last_difficulty_change=payload['change_id'])
                tab = api.tabs(ARTIFACTS_ID)[TAB]['sheetId']
                api.batch(ARTIFACTS_ID, [update(tab, found[0], 1, [encoded(existing)])])
                return existing
            if existing and existing['status'] != 'cancelled':
                return existing
            level = payload.get('level')
            if level not in LEVELS or reference_fact is None:
                raise ValueError('Квест недоступен. Открой меню заново.')
            _, increment, _ = LEVELS[level]
            target = max(reference_fact, fact) + increment
            if payload.get('target') != target:
                return None
            recent = [q['story'] for _, _, q in records if q['peer'] == peer][-3:]
            quest = dict(peer=peer, name=name, week=week['start'], end=week['end'],
                         level=level, story=choose_story(level, recent), reference_fact=reference_fact,
                         accepted_fact=fact, target=target, status='active', accepted_at=stamp(),
                         difficulty_changes=0, hemstitch_week=payload.get('hemstitch_week'))
            tab = api.ensure_tab(ARTIFACTS_ID, TAB, ['quest_key', 'quest_json'])
            write = update(tab, found[0], 1, [encoded(quest)]) if found else append(tab, [key, encoded(quest)])
            api.batch(ARTIFACTS_ID, [write])
            return quest


def save_choice_with_retry(peer, week, payload, name, reference_fact, fact, send):
    deadline = time.monotonic() + 300
    notified = False
    while True:
        try:
            return save_choice(peer, week, payload, name, reference_fact, fact)
        except (Busy, Uncertain) as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            logging.warning('PERSONAL_QUEST_WRITE_RETRY action=%s error=%s',
                            payload['pq'], type(exc).__name__)
            if not notified:
                try:
                    send(peer, '🦉 Таблица занята. Я сам повторю попытку.')
                except Exception:
                    logging.warning('PERSONAL_QUEST_PROGRESS_SEND_FAILED')
                notified = True
            time.sleep(min(remaining, 4 + random.random()))


def award(api, quest):
    inventory, catalog = api.values(ARTIFACTS_ID, ["'Инвентарь'!A2:H", "'Артефакты'!A2:F"])
    rarity = LEVELS[quest['level']][2]
    candidates = {valid_id(row[0]): row for row in catalog if len(row) >= 3
                  and valid_id(row[0]) and str(row[2]).strip() and rarity_key(row[1]) == rarity}
    if not candidates:
        raise ValueError(f'В каталоге нет карточек редкости «{rarity}».')
    owner = str(quest['peer'])
    owned = {}
    for index, row in enumerate(inventory, 1):
        if len(row) >= 6 and str(row[0]).strip() == owner and valid_id(row[2]):
            owned.setdefault(valid_id(row[2]), []).append((index, row))
    options = [ident for ident in candidates if not any(count(row[5]) for _, row in owned.get(ident, []))]
    random.shuffle(options)
    others = [ident for ident in candidates if ident not in options]
    random.shuffle(others)
    selected = (options + others)[:REWARD_COUNT]
    while len(selected) < REWARD_COUNT:
        selected.append(random.choice(list(candidates)))
    tab = api.tabs(ARTIFACTS_ID)['Инвентарь']['sheetId']
    now = stamp()
    writes, rewards = [], []
    for ident, copies in Counter(selected).items():
        row = list(candidates[ident]) + [''] * max(0, 6 - len(candidates[ident]))
        if ident in owned:
            index, existing = owned[ident][0]
            quantity = count(existing[5])
            if quantity != int(quantity):
                raise ValueError('Некорректное число копий в инвентаре.')
            first = existing[6] if len(existing) > 6 else now
            writes.append(update(tab, index, 5, [int(quantity) + copies, first, now]))
        else:
            writes.append(append(tab, [owner, quest['name'], str(ident), str(row[2]), rarity, copies, now, now]))
        photo, image = str(row[4]).strip(), str(row[5]).strip()
        rewards.append(dict(id=ident, name=str(row[2]), rarity=rarity, copies=copies,
                            photo=photo if re.fullmatch(r'photo-?\d+_\d+(?:_[\w-]+)?', photo) else '',
                            image=image if image.startswith(PREFIX) else ''))
    return writes, rewards


def finalize(key, historical_week):
    with _session(write=True) as session:
        api = Sheets(session)
        with api.locked(ARTIFACTS_ID):
            found = next(((index, q) for index, ident, q in rows(api) if ident == key), None)
            if not found:
                return None
            index, quest = found
            if quest['status'] != 'active':
                return quest
            fact = fact_for(historical_week, quest['name']) or 0
            quest.update(status='success' if fact >= quest['target'] else 'failed',
                         final_fact=fact, finished_at=stamp(), delivered=False)
            writes = []
            if quest['status'] == 'success':
                reward_writes, quest['rewards'] = award(api, quest)
                writes.extend(reward_writes)
            tab = api.tabs(ARTIFACTS_ID)[TAB]['sheetId']
            writes.append(update(tab, index, 1, [encoded(quest)]))
            api.batch(ARTIFACTS_ID, writes)
            return quest


def mark_delivered(key):
    with _session(write=True) as session:
        api = Sheets(session)
        with api.locked(ARTIFACTS_ID):
            for index, ident, quest in rows(api):
                if ident == key and not quest.get('delivered'):
                    quest['delivered'] = True
                    tab = api.tabs(ARTIFACTS_ID)[TAB]['sheetId']
                    api.batch(ARTIFACTS_ID, [update(tab, index, 1, [encoded(quest)])])
                    return


def finish_message(quest):
    story = CATALOG[quest['story']]
    title = 'Квест выполнен!' if quest['status'] == 'success' else 'Квест завершён'
    message = f"🦉 {title} «{story['title']}»\n{story[quest['status']]}\n\n"
    message += f"Итог: {mouse_count(quest['final_fact'])} из {quest['target']:g}."
    rewards = quest.get('rewards') or ([quest['reward']] if quest.get('reward') else [])
    photos = []
    for reward in rewards:
        copies = reward.get('copies', 1)
        quantity = f' ×{copies}' if copies > 1 else ''
        message += f"\n🎁 Карточка №{reward['id']} «{reward['name']}»{quantity} · {reward['rarity']}."
        if reward['photo']:
            photos.append(reward['photo'])
        elif reward['image']:
            message += '\n' + reward['image']
    return message, ','.join(dict.fromkeys(photos)) or None


def process_closed(send):
    current = current_week()['start']
    with _session() as session:
        pending = [(key, q) for _, key, q in rows(Sheets(session))
                   if q['week'] < current and (q['status'] == 'active' or
                      q['status'] in ('success', 'failed') and not q.get('delivered'))]
    if not pending:
        return
    history = {w['weekStart']: w for w in read_stats_history()['weeks']} if any(
        q['status'] == 'active' for _, q in pending) else {}
    for index, (key, quest) in enumerate(pending):
        if index:
            time.sleep(QUEST_CLOSE_INTERVAL)
        try:
            if quest['status'] == 'active':
                week = history.get(quest['week'])
                if week is None:
                    continue
                quest = finalize(key, week)
            if quest and quest['status'] in ('success', 'failed') and not quest.get('delivered'):
                message, photo = finish_message(quest)
                send(quest['peer'], message, attachment=photo, random_id=f'personal-quest-finish:{key}')
                mark_delivered(key)
                logging.warning('PERSONAL_QUEST_FINALIZED key=%s status=%s', key, quest['status'])
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 429:
                logging.warning('PERSONAL_QUEST_CLOSE_RATE_LIMIT')
                return
            logging.exception('PERSONAL_QUEST_FINISH_RETRY key=%s', key)
        except Exception:
            logging.exception('PERSONAL_QUEST_FINISH_RETRY key=%s', key)


def worker(send):
    while True:
        try:
            process_closed(send)
        except Exception:
            logging.exception('PERSONAL_QUEST_WORKER_RETRY')
        time.sleep(60)


def handle_message(message, send):
    peer = int(message['peer_id'])
    payload = message.get('payload')
    try:
        payload = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    action = payload.get('pq')
    text = ' '.join(str(message.get('text') or '').casefold().split())
    if text != 'квест' and action not in ('offer', 'accept', 'cancel_offer', 'cancel', 'hemstitch', 'hemstitch_apply', 'change_menu', 'change_offer', 'change'):
        return False

    def inline(text, buttons, attachment=None):
        keyboard = {'inline': True, 'buttons': [[item] for item in buttons]} if buttons else None
        if attachment:
            try:
                send(peer, text, keyboard=keyboard, attachment=attachment)
                return
            except RuntimeError as exc:
                if not str(exc).startswith('VK messages.send error:'):
                    raise
                logging.warning('PERSONAL_QUEST_PHOTO_REJECTED')
        send(peer, text, keyboard=keyboard)

    try:
        week = current_week()
        if action and payload.get('week') != week['start']:
            raise ValueError('Эта кнопка относится к другой неделе. Открой «Квест» заново.')
        key = f"{peer}:{week['start']}"
        with _session() as session:
            quest = next((q for _, ident, q in rows(Sheets(session)) if ident == key), None)
        if action in ('cancel_offer', 'cancel'):
            raise ValueError('Теперь можно сменить сложность. Открой «Квест» заново.')
        if quest and quest['status'] == 'cancelled':
            quest = None
        change_actions = ('change_menu', 'change_offer', 'change')
        if action in change_actions and (not quest or quest['status'] != 'active'):
            raise ValueError('Активного квеста нет.')
        used = quest.get('difficulty_changes', 0) if quest else 0
        if quest:
            snapshot = read_stats_history()
            current_data = next((w for w in snapshot['weeks'] if w['weekStart'] == week['start']), {})
            fact = fact_for(current_data, quest['name']) or 0
            if action in ('change_menu', 'change_offer'):
                if payload.get('attempt') != used or used >= MAX_DIFFICULTY_CHANGES:
                    raise ValueError('Кнопка устарела или использованы обе смены сложности.')
                choices = []
                for level, (label, _, rarity) in LEVELS.items():
                    if level != quest['level']:
                        target = difficulty_target(quest, level)
                        choices.append((level, label, target, rarity))
                if action == 'change_menu':
                    details = '\n'.join(f'{label} · {mouse_count(target)} · {REWARD_COUNT} карточки, {rarity}'
                                        for _, label, target, rarity in choices)
                    inline(f'Осталось смен сложности: {MAX_DIFFICULTY_CHANGES - used}.\n\n{details}',
                           [button(label, pq='change_offer', week=week['start'], attempt=used, level=level)
                            for level, label, _, _ in choices])
                    return True
                choice = next((c for c in choices if c[0] == payload.get('level')), None)
                if choice is None:
                    raise ValueError('Выбери другую сложность.')
                level, label, target, rarity = choice
                warning = ('\n\n⚠️ Твой текущий факт уже достигает новой цели. '
                           'За смену спишется одна попытка.' if fact >= target and target < quest['target'] else '')
                inline(f'{label} квест · {mouse_count(target)}.\n'
                       f'Награда за успех: {REWARD_COUNT} карточки · {rarity}.{warning}',
                       [button('Подтвердить смену', pq='change', week=week['start'], attempt=used,
                               level=level, target=target, change_id=uuid.uuid4().hex, warned=bool(warning)),
                        button('Квест')])
                return True
            if action == 'change':
                if not payload.get('change_id'):
                    raise ValueError('Открой «Квест» заново.')
                if (payload.get('attempt') == used and payload.get('target', float('inf')) <= fact
                        and payload['target'] < quest['target'] and not payload.get('warned')):
                    inline('⚠️ Твой текущий факт уже достигает новой цели. За смену спишется одна попытка.',
                           [button('Подтвердить смену', **dict(payload, warned=True)), button('Квест')])
                    return True
                quest = save_choice_with_retry(peer, week, payload, quest['name'], None, fact, send)
        else:
            participants = stats_get({'action': 'participants'})['participants']
            people = [p['name'] for p in participants if str(p['vkId']) == str(peer)
                      and str(p['status']).strip().casefold() != 'выбыл']
            if len(people) != 1:
                raise ValueError('Квест доступен участникам охоты с привязанным профилем VK.')
            snapshot = read_stats_history()
            if snapshot['currentWeek']['start'] != week['start']:
                raise ValueError('Игровая неделя сменилась. Открой «Квест» заново.')
            adjusted_week = payload.get('hemstitch_week') if action in ('offer', 'accept') else None
            if action == 'hemstitch_apply':
                history = fact_history(snapshot, people[0])
                adjusted_week = max(history, key=lambda start: (history[start], start), default=None)
                if adjusted_week is None or history[adjusted_week] < HEMSTITCH_MICE:
                    raise ValueError('Не нашёл отчёта с 110 мышами для вычета.')
            reference_fact, fact = calculate(snapshot, people[0], adjusted_week)
            if reference_fact is None:
                raise ValueError('Чтобы взять квест, нужны отчёты хотя бы за две из шести завершённых недель.')
            if action == 'hemstitch':
                inline('Вычесть 110 мышей за мережку при расчёте нормы?',
                       [button('Да, вычесть', pq='hemstitch_apply', week=week['start'], attempt=used),
                        button('Квест')])
                return True
            if action in ('offer', 'accept'):
                level = payload.get('level')
                if level not in LEVELS:
                    raise ValueError('Выбери сложность в меню «Квест».')
                label, increment, rarity = LEVELS[level]
                target = max(reference_fact, fact) + increment
                if action == 'accept':
                    quest = save_choice_with_retry(peer, week, payload, people[0], reference_fact, fact, send)
                if not quest:
                    changed = 'Цель обновилась. Проверь её и подтверди снова.\n\n' if action == 'accept' else ''
                    inline(f'{changed}{label} квест · {mouse_count(target)} до {week["endDisplay"]}\n'
                           f'Награда за успех: {REWARD_COUNT} карточки · {rarity}.\n\n{HONESTY}',
                           [button('Принять квест', pq='accept', week=week['start'], level=level, target=target,
                                   attempt=used, hemstitch_week=adjusted_week)])
                    return True
            else:
                base = max(reference_fact, fact)
                adjusted_note = 'Вычел 110 мышей за мережку из расчёта нормы.\n\n' if adjusted_week else ''
                buttons = [
                    button(f'{label} · {mouse_count(base + increment)}', pq='offer', week=week['start'],
                           level=level, attempt=used, hemstitch_week=adjusted_week)
                    for level, (label, increment, _) in LEVELS.items()
                ]
                if not adjusted_week:
                    buttons.append(button('Это слишком сложно!', pq='hemstitch', week=week['start'], attempt=used))
                inline(f'{adjusted_note}🦉 Выбери личный квест до {week["endDisplay"]}.\nОриентир по прошлым неделям: {reference_fact:g} · текущий: {fact:g}.',
                       buttons)
                return True

        used = quest.get('difficulty_changes', 0)
        changed_note = '🦉 Сложность изменена.\n\n' if action == 'change' else ''
        story = CATALOG[quest['story']]
        photo = str(story.get('vk_photo') or '').strip()
        match = re.fullmatch(r'(?:https://(?:m\.)?vk\.(?:com|ru)/)?(photo-?\d+_\d+(?:_[\w-]+)?)(?:[?#][^\s]*)?', photo)
        progress = math.floor(100 * fact / quest['target'])
        completion = ''
        if quest['status'] == 'active' and fact >= quest['target']:
            reward_day = date.fromisoformat(quest['end']) + timedelta(days=1)
            completion = (f'\n\n🎉 Отличная работа, сычик! Ты выполнил личный квест! '
                          f'Награда придёт в личку во вторник, {reward_day:%d.%m}, после подведения итогов.')
        inline(f"{changed_note}🦉 «{story['title']}»\n{story['intro']}\n\n"
               f"Твоя цель до конца недели: {mouse_count(quest['target'])}.\n"
               f"Прогресс: {fact:g} из {quest['target']:g} ({progress}%).{completion}",
               [button('Сменить сложность', pq='change_menu', week=week['start'], attempt=used)]
               if quest['status'] == 'active' and used < MAX_DIFFICULTY_CHANGES else [],
               attachment=match[1] if match else None)
    except ValueError as exc:
        send(peer, f'🦉 {exc}', keyboard=menu())
    except (Busy, Uncertain):
        send(peer, '🦉 Таблица сейчас занята. Нажми ту же кнопку чуть позже.', keyboard=menu())
    except Exception:
        logging.exception('PERSONAL_QUEST_COMMAND_FAILED')
        send(peer, '🦉 Сейчас квесты не открылись. Попробуй чуть позже.', keyboard=menu())
    return True
