"""One-time card gifts and spreadsheet promos redeemed in private VK messages."""
import hashlib
import hmac
import json
import logging
from random import SystemRandom
import re
import time
from threading import Lock

from card_exchange import button, menu, rarity_key
from native_storage import stats_get
from native_treasury import count, read, valid_id
from sheets_api import _session
from website_store import ARTIFACTS_ID, Busy, Sheets, Uncertain, append, stamp, update

TAB = '_CardGifts'
PROMO_BOOK = '1T35iKpzpIdfn1RU8pUTxWm9bAl1tI7Klm2HLl0io7CA'
PROMO_TAB = 'Промокоды'
PROMO_LOG = '_CardPromos'
DATE_HEADER = 'Дата использования'
PROMO_RARITIES = {
    'обычная': 'обычный',
    'необычная': 'необычный',
    'редкая': 'редкий',
    'эпическая': 'эпический',
    'легендарная': 'легендарный',
}
_WAITING_FOR_CODE = {}
_WAITING_LOCK = Lock()
_MENU_COMMANDS = {'меню', 'начать', 'моя коллекция', 'обмен', 'внести данные', 'квест', 'мой прогресс', 'подарить повтор'}
CODE_RE = re.compile(r'(?:подарок\s+)?(СЫЧ-[A-F0-9]{20})', re.IGNORECASE)


def code_hash(code):
    return hashlib.sha256(code.upper().encode()).hexdigest()


def gift_code(secret, peer, event_id):
    key = f'card-gift:{peer}:{event_id}'.encode()
    return 'СЫЧ-' + hmac.new(secret.encode(), key, hashlib.sha256).hexdigest()[:20].upper()


def inventory_rows(inventory, peer, card):
    return [(i, list(row) + [''] * max(0, 8 - len(row)))
            for i, row in enumerate(inventory, 1) if len(row) >= 3
            and str(row[0]).strip() == str(peer) and valid_id(row[2]) == card]


def quantities(rows):
    result = [count(row[5]) for _, row in rows]
    if any(value != int(value) for value in result):
        raise ValueError('В инвентаре есть некорректное количество копий.')
    return [int(value) for value in result]


def journal(api):
    if TAB not in api.tabs(ARTIFACTS_ID):
        return []
    return api.values(ARTIFACTS_ID, [f"'{TAB}'!A2:B"])[0]


def locate(rows, digest):
    return next(((i, json.loads(row[1])) for i, row in enumerate(rows, 1)
                 if len(row) >= 2 and row[0] == digest), None)


def make_gift(owner, card, code):
    digest = code_hash(code)
    with _session(write=True) as session:
        api = Sheets(session)
        with api.locked(ARTIFACTS_ID):
            rows = journal(api)
            found = locate(rows, digest)
            if found:
                if found[1]['owner'] != owner or found[1]['card'] != card:
                    raise ValueError('Этот запрос относится к другому подарку.')
                return found[1]
            inventory, catalog = api.values(ARTIFACTS_ID, ["'Инвентарь'!A2:H", "'Артефакты'!A2:F"])
            source = inventory_rows(inventory, owner, card)
            copies = quantities(source)
            if sum(copies) < 2:
                raise ValueError('Для подарка нужны хотя бы две копии карточки.')
            row = next((r for r in catalog if len(r) >= 3 and valid_id(r[0]) == card), None)
            if row is None:
                raise ValueError('Карточка не найдена в каталоге.')
            photo = str(row[4]).strip() if len(row) > 4 else ''
            now = stamp()
            gift = dict(owner=owner, card=card, name=str(row[2]), rarity=str(row[1]), issued_at=now,
                        photo=photo if re.fullmatch(r'photo-?\d+_\d+(?:_[\w-]+)?', photo) else '')
            index = next(i for i in range(len(source) - 1, -1, -1) if copies[i])
            source_index, old = source[index]
            inventory_id = api.tabs(ARTIFACTS_ID)['Инвентарь']['sheetId']
            tab = api.ensure_tab(ARTIFACTS_ID, TAB, ['code_hash', 'gift_json'])
            api.batch(ARTIFACTS_ID, [
                update(inventory_id, source_index, 5, [copies[index] - 1, old[6], now]),
                append(tab, [digest, json.dumps(gift, ensure_ascii=False)]),
            ])
            return gift


def check_gift(found, peer):
    if not found:
        raise ValueError('Промокод не найден.')
    _, gift = found
    if gift['owner'] == peer:
        raise ValueError('Свой подарок забрать нельзя.')
    recipient = gift.get('recipient')
    if recipient is not None:
        if recipient == peer:
            raise ValueError('Ты уже использовал этот промокод. Карточка в твоей коллекции.')
        raise ValueError('Промокод уже использован.')
    return gift


def redeem(peer, name, digest):
    with _session(write=True) as session:
        api = Sheets(session)
        with api.locked(ARTIFACTS_ID):
            found = locate(journal(api), digest)
            gift = check_gift(found, peer)
            if not gift.get('issued_at'):
                raise ValueError('Для этого промокода списание не подтверждено.')
            inventory = api.values(ARTIFACTS_ID, ["'Инвентарь'!A2:H"])[0]
            card = gift['card']
            recipient = inventory_rows(inventory, peer, card)
            recipient_quantities = quantities(recipient)
            tabs = api.tabs(ARTIFACTS_ID)
            tab = tabs['Инвентарь']['sheetId']
            now = stamp()
            writes = []
            if recipient:
                target_index, old = recipient[0]
                writes.append(update(tab, target_index, 5, [recipient_quantities[0] + 1, old[6], now]))
            else:
                writes.append(append(tab, [str(peer), name, str(card), gift['name'], gift['rarity'], 1, now, now]))
            gift.update(recipient=peer, redeemed_at=now)
            writes.append(update(tabs[TAB]['sheetId'], found[0], 1, [json.dumps(gift, ensure_ascii=False)]))
            api.batch(ARTIFACTS_ID, writes)
            return gift


def participant_name(peer):
    people = stats_get({'action': 'participants'})['participants']
    names = {p['name'] for p in people if str(p.get('vkId')) == str(peer)
             and str(p.get('status')).strip().casefold() != 'выбыл'}
    if len(names) != 1:
        raise ValueError('Карточку могут получить участники охоты с привязанным VK-профилем.')
    return names.pop()


def promo_row(api, digest):
    rows = api.values(PROMO_BOOK, [f"'{PROMO_TAB}'!A:D"], formatted=True)[0]
    if not rows or rows[0][:3] != ['Промокод', 'Тип карточек', 'Статус']:
        raise RuntimeError('Unexpected promo sheet headers')
    header = rows[0][3] if len(rows[0]) > 3 else ''
    if header not in ('', DATE_HEADER):
        raise RuntimeError('Promo date column is already in use')
    matches = [(index, row + [''] * (4 - len(row)))
               for index, row in enumerate(rows[1:], 1)
               if row and code_hash(str(row[0]).strip()) == digest]
    if len(matches) > 1:
        raise ValueError('Этот промокод нельзя погасить. Обратись к организатору.')
    if not matches:
        raise ValueError('Промокод не найден.')
    index, row = matches[0]
    return index, row, header


def promo_reward(api, peer, name, rarity, digest, journal_id):
    inventory, catalog = api.values(ARTIFACTS_ID, ["'Инвентарь'!A2:H", "'Артефакты'!A2:F"])
    owned = {valid_id(row[2]) for row in inventory if len(row) >= 6
             and str(row[0]).strip() == str(peer) and count(row[5]) > 0}
    candidates = {valid_id(row[0]): row for row in catalog
                  if len(row) >= 3 and valid_id(row[0]) and rarity_key(row[1]) == rarity}
    missing = list(candidates.keys() - owned)
    if not candidates:
        raise ValueError('В каталоге нет карточек указанной редкости.')
    if not missing:
        raise ValueError('У тебя уже есть все карточки этой редкости. Промокод остался доступен.')

    card = SystemRandom().choice(missing)
    row = candidates[card]
    photo = str(row[4]).strip() if len(row) > 4 else ''
    now = stamp()
    reward = dict(recipient=peer, card=card, name=str(row[2]), rarity=str(row[1]), redeemed_at=now,
                  photo=photo if re.fullmatch(r'photo-?\d+_\d+(?:_[\w-]+)?', photo) else '')
    inventory_id = api.tabs(ARTIFACTS_ID)['Инвентарь']['sheetId']
    recipient = inventory_rows(inventory, peer, card)
    if recipient:
        index, old = recipient[0]
        award = update(inventory_id, index, 5, [1, old[6] or now, now])
    else:
        award = append(inventory_id, [str(peer), name, str(card), reward['name'], reward['rarity'], 1, now, now])
    # Commit the card and the one-time claim together. A retry can finish the
    # status update in the other workbook without granting a second card.
    api.batch(ARTIFACTS_ID, [award, append(journal_id, [digest, json.dumps(reward, ensure_ascii=False)])])
    return reward


def redeem_promo(peer, name, digest):
    with _session(write=True) as session:
        api = Sheets(session)
        with api.locked(ARTIFACTS_ID):
            index, row, header = promo_row(api, digest)
            log = api.tabs(ARTIFACTS_ID).get(PROMO_LOG)
            found = locate(api.values(ARTIFACTS_ID, [f"'{PROMO_LOG}'!A2:B"])[0], digest) if log else None
            reward = found[1] if found else None
            status = row[2].strip().casefold()
            if status == 'использован' and (not reward or row[3]):
                raise ValueError('Промокод уже использован.')
            if not reward:
                if status != 'выдан':
                    raise ValueError('Этот промокод сейчас нельзя погасить.')
                if row[3]:
                    raise ValueError('Этот промокод нельзя погасить. Обратись к организатору.')
                journal_id = api.ensure_tab(ARTIFACTS_ID, PROMO_LOG, ['code_hash', 'reward_json'])
                rarity = rarity_key(row[1])
                reward = promo_reward(api, peer, name, PROMO_RARITIES.get(rarity, rarity), digest, journal_id)
                index, _, header = promo_row(api, digest)
            sheet = api.tabs(PROMO_BOOK)[PROMO_TAB]['sheetId']
            writes = [update(sheet, index, 2, ['Использован', reward['redeemed_at'].split()[0]])]
            if not header:
                writes.append(update(sheet, 0, 3, [DATE_HEADER]))
            api.batch(PROMO_BOOK, writes)
            if reward['recipient'] != peer:
                raise ValueError('Промокод уже использован.')
            return reward


def handle_message(message, event_id, send, secret):
    raw = str(message.get('text') or '').strip()
    text = ' '.join(raw.casefold().split())
    peer = int(message['peer_id'])
    payload = message.get('payload') or {}
    try:
        payload = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        payload = {}
    action = payload.get('gift') if isinstance(payload, dict) else None
    match = CODE_RE.fullmatch(text)
    looks_like_code = bool(re.match(r'^(?:подарок(?:\s|$)|сыч[-–—\s])', text))
    offer = re.fullmatch(r'подарить\s+(\d{1,3})', text)
    with _WAITING_LOCK:
        now = time.monotonic()
        for expired in [user for user, until in _WAITING_FOR_CODE.items() if until <= now]:
            _WAITING_FOR_CODE.pop(expired, None)
        if text in _MENU_COMMANDS or offer or action == 'redeem':
            _WAITING_FOR_CODE.pop(peer, None)
        awaiting_code = peer in _WAITING_FOR_CODE and not action and not payload
        if match:
            _WAITING_FOR_CODE.pop(peer, None)
    if not awaiting_code and text not in ('подарить повтор', 'у меня есть промокод') and not match and not looks_like_code and not offer and action != 'redeem':
        return False

    try:
        if text == 'у меня есть промокод':
            with _WAITING_LOCK:
                _WAITING_FOR_CODE[peer] = time.monotonic() + 300
            send(peer, '🎁 Пришли промокод целиком.', keyboard=menu())
        elif text == 'подарить повтор':
            cards = read('collection', str(peer))['personal']['cards']
            duplicates = [card for card in cards if card['count'] >= 2]
            lines = [f"№{card['id']} · {card['name']} ×{card['count']:g}" for card in duplicates]
            send(peer, ('Напиши «Подарить» и номер карточки. Например: Подарить 64.\n\n' +
                        '\n'.join(lines)) if lines else 'Пока нет повторных карточек для подарка.', keyboard=menu())
        elif offer:
            card = valid_id(offer[1])
            ident = event_id or message.get('conversation_message_id') or message.get('id')
            if not card or not ident:
                raise ValueError('Не удалось определить номер карточки или сообщения.')
            code = gift_code(secret, peer, ident)
            gift = make_gift(peer, card, code)
            if gift.get('recipient') is not None:
                raise ValueError('Этот промокод уже закрыт. Создай новый подарок.')
            send(peer, f'🎁 Одноразовый промокод для карточки №{card}:\n{code}\n\n'
                       'Копия списана из твоей коллекции. Перешли код получателю, чтобы он забрал карточку.',
                 keyboard=menu(), random_id=f'gift-create:{peer}:{ident}')
        elif action == 'redeem':
            digest = payload.get('code_hash')
            if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
                raise ValueError('Некорректный промокод.')
            gift = redeem(peer, participant_name(peer), digest)
            send(peer, f"🎁 Подарок принят: карточка №{gift['card']} «{gift['name']}».",
                 attachment=gift.get('photo') or None, keyboard=menu(), random_id=f'gift-redeem:{digest}')
        elif match:
            digest = code_hash(match[1])
            with _session() as session:
                gift = check_gift(locate(journal(Sheets(session)), digest), peer)
            send(peer, f"🎁 Принять карточку №{gift['card']}?",
                 keyboard={'inline': True, 'buttons': [[button('Принять подарок', gift='redeem', code_hash=digest)]]})
        elif awaiting_code and raw and not looks_like_code:
            digest = code_hash(raw)
            reward = redeem_promo(peer, participant_name(peer), digest)
            with _WAITING_LOCK:
                _WAITING_FOR_CODE.pop(peer, None)
            send(peer, f"🎁 Промокод погашен. Твоя карточка №{reward['card']} «{reward['name']}».",
                 attachment=reward.get('photo') or None, keyboard=menu(), random_id=f'card-promo:{digest}')
        else:
            raise ValueError('Неверный формат промокода. Скопируй код целиком, начиная с «СЫЧ-».')
    except ValueError as exc:
        send(peer, f'🦉 {exc}', keyboard=menu())
    except (Busy, Uncertain):
        send(peer, '🦉 Таблица сейчас занята. Повтори запрос или нажми ту же кнопку чуть позже.', keyboard=menu())
    except Exception:
        logging.exception('CARD_GIFT_FAILED')
        send(peer, '🦉 Сейчас операция с карточками недоступна. Попробуй чуть позже.', keyboard=menu())
    return True
