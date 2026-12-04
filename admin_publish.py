"""Owner-only DM composer. Drafts and send identities survive process restarts."""
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager

import requests
import quiet_vote_test
from sheets_api import _session, SHEET_ID
from website_store import Sheets, Busy, append, update

PHRASE = 'Сыч, неси депешу'
TARGET = 2000000002
TTL = 600
TAB = '_AdminBroadcasts'
LOCK_ID = 1937152403
LOCK_KEY = 'owlet_admin_broadcast_v1'
_owner = None
_owner_guard = threading.Lock()


def _reset_owner_guard_after_fork():
    global _owner_guard
    _owner_guard = threading.Lock()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_owner_guard_after_fork)


def normalized(text):
    return ' '.join(re.findall(r'[а-яa-z0-9]+', str(text).casefold().replace('ё', 'е')))


def resolve_owner():
    global _owner
    # A verified identity is immutable for this process. Never wait on a stale
    # inherited initialization lock to use an already verified owner.
    if _owner is not None:
        return _owner
    with _owner_guard:
        if _owner is None:
            with _session() as session:
                rows = Sheets(session).values(SHEET_ID, ["'Участники'!A2:C"])[0]
            matches = [r for r in rows if r and sorted(normalized(r[0]).split()) == ['анна', 'платонова']]
            if len(matches) != 1 or len(matches[0]) < 2 or not str(matches[0][1]).isdigit():
                raise ValueError('Не найден единственный VK ID Анны Платоновой в участниках')
            if len(matches[0]) > 2 and str(matches[0][2]).casefold().strip() == 'выбыл':
                raise ValueError('Организатор отмечен как выбывший')
            _owner = int(matches[0][1])
            if _owner <= 0:
                raise ValueError('Некорректный VK ID организатора')
            logging.info('ADMIN_PUBLISH_OWNER verified vk_id=%s', _owner)
        return _owner


class GoogleDraftStore:
    def __init__(self, owner, tab=TAB):
        self.owner = owner
        self.tab = tab

    @contextmanager
    def locked(self):
        book = os.environ.get('QUEST_SPREADSHEET_ID', '').strip()
        if not book or book == SHEET_ID:
            raise ValueError('Для черновиков нужна отдельная книга квестов')
        with _session(write=True) as session:
            api = Sheets(session)
            owner = uuid.uuid4().hex
            metadata = dict(metadataId=LOCK_ID, metadataKey=LOCK_KEY, metadataValue=owner,
                            location={'spreadsheet': True}, visibility='DOCUMENT')
            try:
                api.batch(book, [{'createDeveloperMetadata': {'developerMetadata': metadata}}])
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 400:
                    current = api.get(book, fields='developerMetadata').get('developerMetadata', [])
                    if any(m.get('metadataId') == LOCK_ID for m in current):
                        raise Busy('Черновик занят, повтори действие через несколько секунд') from exc
                raise
            try:
                sid = api.ensure_tab(book, self.tab, ['owner_vk_id', 'state_json'])
                rows = api.values(book, [f"'{self.tab}'!A2:B"])[0]
                found = [(i+1, r) for i, r in enumerate(rows) if r and str(r[0]) == str(self.owner)]
                if len(found) > 1:
                    raise ValueError('Повторные состояния организатора')
                index, row = found[0] if found else (None, [])
                state = json.loads(row[1]) if len(row) > 1 else {'phase': 'closed', 'last_cid': 0}
                migrated = state.get('ordering_version') != 2
                if migrated:
                    logging.warning('ADMIN_PUBLISH order migration previous=%s phase=%s',
                                    state.get('last_cid'), state.get('phase'))
                    state['last_cid'] = 0
                    state['ordering_version'] = 2
                class Transaction:
                    def __init__(self):
                        self.state = state
                        self.exists = bool(found)
                        self.migrated = migrated
                    def save(tx, value):
                        nonlocal index
                        value = dict(value, ordering_version=2)
                        record = [str(self.owner), json.dumps(value, ensure_ascii=False)]
                        api.batch(book, [update(sid, index, 0, record) if index is not None else append(sid, record)])
                        if index is None:
                            index = len(rows) + 1
                        tx.state = value
                yield Transaction()
            finally:
                if not api.uncertain:
                    api.batch(book, [{'deleteDeveloperMetadata': {'dataFilter': {'developerMetadataLookup': {
                        'metadataId': LOCK_ID, 'metadataKey': LOCK_KEY, 'metadataValue': owner}}}}])


def keyboard(nonce, retry=False):
    actions = [('send', 'Проверить отправку' if retry else 'Отправить', 'positive')]
    if not retry:
        actions.append(('cancel', 'Отмена', 'negative'))
    return {'inline': True, 'buttons': [[{'action': {'type': 'text', 'label': label + ' ' + nonce[:8].upper(),
        'payload': json.dumps({'kind': 'admin_publish', 'nonce': nonce, 'action': action})}, 'color': color}
        for action, label, color in actions]]}


def content(message):
    text = str(message.get('text') or '').strip()
    photos = []
    if message.get('fwd_messages'):
        raise ValueError('Пришли текст и фотографии напрямую, без пересылки сообщений.')
    for attachment in message.get('attachments') or []:
        if attachment.get('type') == 'link':
            continue  # The URL remains in the literal message text.
        if attachment.get('type') != 'photo':
            raise ValueError('Поддерживаются текст и фотографии. Пришли картинку как фото, а не файл.')
        photo = attachment.get('photo') or {}
        owner, ident = photo.get('owner_id'), photo.get('id')
        if not isinstance(owner, int) or not owner or not isinstance(ident, int) or ident <= 0:
            raise ValueError('Не удалось прочитать фотографию.')
        key = photo.get('access_key') or ''
        if key and not re.fullmatch(r'[A-Za-z0-9_-]+', str(key)):
            raise ValueError('Некорректный ключ фотографии.')
        photos.append(f'photo{owner}_{ident}' + (f'_{key}' if key else ''))
    if not text and not photos:
        raise ValueError('Пришли текст, фотографию или текст с фотографиями одним сообщением.')
    if len(text) > 3900 or len(photos) > 10:
        raise ValueError('В одном сообщении можно до 3900 символов и до 10 фотографий.')
    return text, ','.join(photos)


class Publisher:
    def __init__(self, owner, store, send, now=time.time):
        self.owner, self.store, self.send, self.now = owner, store, send, now

    def reply(self, text, key, **kwargs):
        self.send(self.owner, text, random_id='admin-dm:' + str(key), **kwargs)

    def message(self, message):
        if int(message.get('from_id') or 0) != self.owner or int(message.get('peer_id') or 0) != self.owner:
            return False
        cid = int(message.get('conversation_message_id') or 0)
        if cid <= 0:
            return False
        command = re.fullmatch(r'(отправить|проверить отправку|отмена) ([a-f0-9]{8})',
                               normalized(message.get('text', '')))
        if command:
            with self.store.locked() as tx:
                nonce = tx.state.get('nonce', '')
                if not nonce or command[2] != nonce[:8]:
                    self.reply('Это кнопка другого черновика. Используй кнопки под последним предпросмотром.',
                               f'stale-button:{cid}')
                    return True
            return self.callback({'user_id': self.owner, 'peer_id': self.owner,
                'payload': {'kind': 'admin_publish', 'nonce': nonce,
                            'action': 'cancel' if command[1] == 'отмена' else 'send'}})
        with self.store.locked() as tx:
            state = dict(tx.state)
            logging.warning('ADMIN_PUBLISH_MESSAGE order=%s previous=%s phase=%s',
                            cid, state.get('last_cid', 0), state.get('phase'))
            if cid <= state.get('last_cid', 0):
                return True
            phase = state.get('phase', 'closed')
            expired = False
            received = min(self.now(), float(message.get('date') or self.now()))
            if phase in ('awaiting', 'preview') and received > state.get('expires', 0):
                state = {'phase': 'closed', 'last_cid': state.get('last_cid', 0)}
                phase = 'closed'
                expired = True
            text = normalized(message.get('text', ''))
            if phase == 'closed' and text != normalized(PHRASE):
                if expired:
                    tx.save({'phase': 'closed', 'last_cid': cid})
                    self.reply('Время черновика истекло. Начни снова с кодовой фразы.', f'expired-message:{cid}')
                    return True
                return False
            state['last_cid'] = cid
            if phase == 'sending':
                tx.save(state)
                self.reply('Предыдущая отправка ещё не подтверждена. Нажми кнопку ещё раз: дубля не будет.',
                           f'pending:{cid}', keyboard=keyboard(state['nonce'], retry=True))
                return True
            if text == normalized(PHRASE):
                state = {'phase': 'awaiting', 'last_cid': cid, 'expires': self.now() + TTL}
                tx.save(state)
                self.reply('🦉 Режим депеши открыт на 10 минут. Пришли текст и/или до 10 фото одним сообщением. '
                           'Новое сообщение заменяет черновик. Для выхода напиши «Отмена».', f'open:{cid}')
                return True
            if text == 'отмена':
                tx.save({'phase': 'closed', 'last_cid': cid})
                self.reply('Депеша отменена. Режим закрыт.', f'cancel:{cid}')
                return True
            try:
                body, photos = content(message)
            except ValueError as exc:
                tx.save(state)
                self.reply(str(exc), f'invalid:{cid}')
                return True
            state.update(phase='preview', nonce=uuid.uuid4().hex, text=body,
                         attachment=photos, expires=self.now() + TTL)
            tx.save(state)
            self.reply(body, f'preview:{state["nonce"]}', attachment=photos or None)
            self.reply('Так будет выглядеть сообщение в «Сычиной охоте». Отправить от лица Робосычика?',
                       f'controls:{state["nonce"]}', keyboard=keyboard(state['nonce']))
            logging.warning('ADMIN_PUBLISH_PREVIEW sent order=%s photos=%s', cid, bool(photos))
        return True

    def callback(self, event):
        payload = event.get('payload') or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return False
        if not isinstance(payload, dict) or payload.get('kind') != 'admin_publish':
            return False
        if int(event.get('user_id') or 0) != self.owner or int(event.get('peer_id') or 0) != self.owner:
            return True
        with self.store.locked() as tx:
            state = dict(tx.state)
            nonce, action = payload.get('nonce'), payload.get('action')
            if not nonce or nonce != state.get('nonce') or action not in ('send', 'cancel'):
                return True
            phase = state.get('phase')
            logging.warning('ADMIN_PUBLISH_CONFIRM action=%s phase=%s', action, phase)
            if phase == 'closed':
                self.reply('Эта депеша уже отправлена или отменена. Режим закрыт.', 'closed:' + nonce)
                return True
            if phase == 'preview' and self.now() > state.get('expires', 0):
                tx.save({'phase': 'closed', 'last_cid': state.get('last_cid', 0)})
                self.reply('Время черновика истекло. Начни снова с кодовой фразы.', 'expired:' + nonce)
                return True
            if phase not in ('preview', 'sending'):
                return True
            if action == 'cancel':
                if phase == 'sending':
                    self.reply('Отправка уже началась. Проверь её той же кнопкой.', 'uncertain:' + nonce,
                               keyboard=keyboard(nonce, retry=True))
                    return True
                tx.save({'phase': 'closed', 'nonce': nonce, 'last_cid': state.get('last_cid', 0)})
                self.reply('Депеша отменена. Режим закрыт.', 'cancelled:' + nonce)
                return True
            state['phase'] = 'sending'
            tx.save(state)
            try:
                delivery = self.send(TARGET, state['text'], attachment=state['attachment'] or None,
                                     random_id='admin-publish:' + nonce)
            except Exception as exc:
                if isinstance(exc, RuntimeError) and str(exc).startswith('VK messages.send error:'):
                    state['phase'] = 'preview'
                    tx.save(state)
                    self.reply('VK отклонил сообщение. Можно прислать исправленный черновик или отменить депешу.',
                               'rejected:' + nonce, keyboard=keyboard(nonce))
                    return True
                logging.warning('ADMIN_PUBLISH delivery not confirmed; draft retained')
                self.reply('VK пока не подтвердил отправку. Нажми «Проверить отправку»: повтор использует тот же номер депеши.',
                           'retry:' + nonce, keyboard=keyboard(nonce, retry=True))
                return True
            tx.save({'phase': 'closed', 'nonce': nonce, 'last_cid': state.get('last_cid', 0)})
            logging.warning('ADMIN_PUBLISH_SENT response=%s', delivery.get('response') if isinstance(delivery, dict) else bool(delivery))
            self.reply('🦉 Депеша отправлена в «Сычиную охоту». Режим закрыт.', 'sent:' + nonce)
        return True


def verified_message(message, token, owner, max_age=TTL):
    """The public callback body cannot authorize publishing by claiming a VK ID.

    Fetch incoming DM content independently from VK. The durable high-water CID
    rejects replays. Confirmation buttons carry a fresh private 128-bit nonce.
    """
    if int(message.get('peer_id') or 0) != owner:
        return None
    mid = int(message.get('id') or 0)
    cid = int(message.get('conversation_message_id') or 0)
    if mid <= 0 and cid <= 0:
        logging.warning('ADMIN_PUBLISH verification has no message identifier')
        return None
    method = 'messages.getById' if mid > 0 else 'messages.getByConversationMessageId'
    params = {'access_token': token, 'v': '5.199'}
    params.update({'message_ids': mid} if mid > 0 else {'peer_id': owner, 'conversation_message_ids': cid})
    group = os.environ.get('VK_GROUP_ID', '').strip()
    if group.isdigit():
        params['group_id'] = int(group)
    response = requests.post('https://api.vk.com/method/' + method, data=params, timeout=10)
    response.raise_for_status()
    result = response.json()
    if result.get('error'):
        logging.warning('ADMIN_PUBLISH verification failed method=%s vk_code=%s', method, result['error'].get('error_code'))
        return None
    items = result.get('response', {}).get('items', [])
    matches = [m for m in items if (int(m.get('id') or 0) == mid if mid > 0 else
                                  int(m.get('conversation_message_id') or 0) == cid)
               and int(m.get('from_id') or 0) == owner and int(m.get('peer_id') or 0) == owner
               and not m.get('out') and (max_age is None or time.time() - int(m.get('date') or 0) <= max_age)]
    if len(matches) != 1:
        logging.warning('ADMIN_PUBLISH verification rejected method=%s items=%s', method, len(items))
        return None
    actual = dict(matches[0])
    # Private callbacks can omit conversation_message_id; VK's verified global
    # message ID is still monotonic for this private dialog.
    actual['conversation_message_id'] = int(actual.get('id') or actual.get('conversation_message_id') or 0)
    return actual


def handle_message(message, send, token):
    if handle_reminder(message, send, token):
        return True
    owner = resolve_owner()
    if int(message.get('peer_id') or 0) != owner:
        return False
    logging.warning('ADMIN_PUBLISH_CALLBACK mid=%s cid=%s author_present=%s',
                    message.get('id'), message.get('conversation_message_id'), bool(message.get('from_id')))
    actual = verified_message(message, token, owner)
    if not actual:
        return False
    try:
        if normalized(actual.get('text', '')) == normalized(quiet_vote_test.COMMAND):
            quiet_vote_test.publish(send, token, actual['conversation_message_id'])
            send(owner, '🦉 Тестовые кнопки отправлены в чат 2000000001. Нажми одну из них там.',
                 random_id=f'quiet-vote-test-open:{actual["conversation_message_id"]}')
            return True
        return Publisher(owner, GoogleDraftStore(owner), send).message(actual)
    except Exception:
        logging.exception('ADMIN_PUBLISH draft operation failed')
        send(owner, 'Не удалось сохранить черновик. Повтори сообщение чуть позже.',
             random_id=f'admin-draft-error:{actual["conversation_message_id"]}')
        return True


def handle_callback(event, send, token):
    """Legacy callback buttons only refresh controls; publishing requires a verified DM."""
    owner = resolve_owner()
    handled = True
    try:
        if int(event.get('user_id') or 0) != owner or int(event.get('peer_id') or 0) != owner:
            return True
        payload = event.get('payload') or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict) or payload.get('kind') != 'admin_publish':
            return False
        with GoogleDraftStore(owner).locked() as tx:
            nonce = tx.state.get('nonce')
            if not nonce or payload.get('nonce') != nonce:
                return True
            if tx.state.get('phase') in ('preview', 'sending'):
                send(owner, 'Подтверждение обновлено. Используй эти кнопки в личных сообщениях.',
                     keyboard=keyboard(nonce, retry=tx.state['phase'] == 'sending'),
                     random_id='admin-refresh-controls:' + nonce)
            else:
                send(owner, 'Этот черновик уже закрыт.', random_id='admin-closed-controls:' + nonce)
    except Exception:
        logging.exception('ADMIN_PUBLISH confirmation failed')
        # Keep the same draft/send identity when the storage outcome is uncertain.
        if int(event.get('user_id') or 0) == owner and int(event.get('peer_id') or 0) == owner:
            send(owner, 'Не удалось подтвердить действие. Нажми ту же кнопку ещё раз чуть позже.',
                 random_id='admin-action-error:' + str(event.get('event_id', '')))
        handled = True
    if (handled and int(event.get('user_id') or 0) == owner
            and int(event.get('peer_id') or 0) == owner and event.get('event_id')):
        try:
            response = requests.post('https://api.vk.com/method/messages.sendMessageEventAnswer',
                data={'access_token': token, 'v': '5.199', 'event_id': event['event_id'],
                      'user_id': owner, 'peer_id': owner, 'event_data': json.dumps({
                          'type': 'show_snackbar', 'text': 'Ответ — в личных сообщениях Робосычика.'}, ensure_ascii=False)}, timeout=10)
            response.raise_for_status()
        except Exception:
            logging.warning('ADMIN_PUBLISH callback acknowledgement not confirmed')
    return handled


def prepare(send=None, token=None):
    """Initialize storage and recover only a recent, verified owner command."""
    try:
        owner = resolve_owner()
        with GoogleDraftStore(owner).locked() as tx:
            if not tx.state:
                raise ValueError('Invalid draft store')
            if not tx.exists or tx.migrated:
                tx.save(tx.state)
        logging.warning('ADMIN_PUBLISH_READY owner_vk_id=%s version=4', owner)
        if send and token:
            recover_command(owner, send, token)
    except Exception:
        logging.exception('ADMIN_PUBLISH initialization failed')


def recover_command(owner, send, token):
    """Recover a recent verified DM, including an explicit owner's confirmation."""
    params = {'access_token': token, 'v': '5.199', 'peer_id': owner, 'count': 5}
    group = os.environ.get('VK_GROUP_ID', '').strip()
    if group.isdigit():
        params['group_id'] = int(group)
    response = requests.post('https://api.vk.com/method/messages.getHistory', data=params, timeout=10)
    response.raise_for_status()
    result = response.json()
    if result.get('error'):
        logging.warning('ADMIN_PUBLISH recovery history unavailable vk_code=%s', result['error'].get('error_code'))
        return
    incoming = next((m for m in result.get('response', {}).get('items', [])
                     if int(m.get('from_id') or 0) == owner and not m.get('out')), None)
    if not incoming or time.time() - int(incoming.get('date') or 0) > TTL:
        return
    if normalized(incoming.get('text', '')) != normalized(PHRASE):
        with GoogleDraftStore(owner).locked() as tx:
            if tx.state.get('phase') not in ('awaiting', 'preview'):
                return
    actual = verified_message(incoming, token, owner)
    if actual:
        handled = Publisher(owner, GoogleDraftStore(owner), send).message(actual)
        logging.warning('ADMIN_PUBLISH_RECOVERY handled=%s mid=%s', handled, incoming.get('id'))


REMINDER_COMMAND = 'пни должников'
REMINDER_ACTION = re.compile(r'^(отправить пинок|отменить пинок|правка (?:без данных|ноль)) ([a-f0-9]{12})(?:\s+([\s\S]+))?$', re.I)
REMINDER_GROUPS = ('Без отчёта', 'Факт 0')
REMINDER_SELECTIONS = {'без отчёта': (0,), 'факт 0': (1,), 'обе группы': (0, 1)}
REMINDER_SELECT = re.compile(r'^(без отчёта|факт 0|обе группы) ([a-f0-9]{12})$', re.I)
REMINDER_TEXTS = (
    'Сычики, отчёта за эту неделю всё ещё нет. Не откладывайте: внесите план и факт. 🦉',
    'Сычики, в отчёте всё ещё 0 мышей. Пора за иголку! Если мыши уже вышиты, обновите факт. 🐭',
)


def reminder_groups(stats, members):
    records = {row['name']: row for row in stats['currentRecords']}
    active = {str(p['vkId']): p['name'] for p in stats['participants']
              if p['status'] != 'выбыл' and str(p['vkId']).isdigit()}
    departed = {str(p['vkId']) for p in stats['participants'] if p['status'] == 'выбыл'}
    groups = [{}, {}]
    for member in members:
        vk_id = str(member['vkId'])
        if not re.fullmatch(r'[1-9]\d{0,19}', vk_id) or vk_id in departed:
            continue
        name = active.get(vk_id) or member['name']
        row = records.get(name)
        if row and row.get('factEntered') and row['fact'] != 0:
            continue
        group = int(bool(row and row.get('factEntered')))
        groups[group][vk_id] = re.sub(r'[\[\]|\r\n]', ' ', name)[:100]
    return groups


def reminder_messages(groups, texts):
    messages = []
    for group, body in zip(groups, texts):
        ordered = sorted(group.items(), key=lambda item: (item[1].casefold(), item[0]))
        if ordered:
            tags = ', '.join(f'@id{vk_id}' for vk_id, _ in ordered)
            messages.append(f'{body}\n\n{tags}')
    return messages


REMINDER_BUTTONS = {
    'Без отчёта': 'Без отчёта',
    'Факт 0': 'Факт 0',
    'Обе группы': 'Обе группы',
    'Отправить': 'Отправить пинок',
    'Отмена': 'Отменить пинок',
}


def reminder_button(label, nonce, color='secondary'):
    return {'action': {'type': 'text', 'label': label, 'payload': json.dumps(
        {'kind': 'debtor_reminder', 'nonce': nonce})}, 'color': color}


def reminder_button_command(message, text):
    payload = message.get('payload')
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return text
    if isinstance(payload, dict) and payload.get('kind') == 'debtor_reminder' and text in REMINDER_BUTTONS:
        nonce = payload.get('nonce')
        if isinstance(nonce, str) and re.fullmatch(r'[a-f0-9]{12}', nonce):
            return f'{REMINDER_BUTTONS[text]} {nonce}'
    return text


def reminder_preview(reply, state):
    nonce = state['nonce']
    groups = state['groups']
    for index, chunk in enumerate(reminder_messages(groups, state['texts'])):
        reply(chunk, f'{nonce}:preview:{index}')
    buttons = [reminder_button('Отправить', nonce, 'positive'), reminder_button('Отмена', nonce, 'negative')]
    labels = ('Правка без данных', 'Правка ноль')
    counts = ', '.join(f'{title}: {len(groups[i])}' for i, title in enumerate(REMINDER_GROUPS)
                       if i in state.get('selected', (0, 1)))
    edits = ' или '.join(f'«{labels[i]} {nonce} новый текст»' for i, group in enumerate(groups) if group)
    reply(f'{counts}.\n\nДля правки напиши {edits}. Черновик действует 10 минут.',
          nonce + ':controls', keyboard={'inline': True, 'buttons': [buttons]})


def handle_reminder(message, send, token):
    raw = str(message.get('text') or '').strip()
    raw = reminder_button_command(message, raw)
    if normalized(raw) != REMINDER_COMMAND and not REMINDER_ACTION.fullmatch(raw) and not REMINDER_SELECT.fullmatch(raw):
        return False
    peer = int(message.get('peer_id') or 0)
    if not 0 < peer < 2000000000:
        return True

    def reply(body, key, **options):
        send(peer, body, random_id=f'reminder:{peer}:{key}', **options)

    try:
        from native_storage import stats_get
        from app import vk_get_chat_members

        if peer != resolve_owner():
            participants = stats_get({'action': 'participants'})['participants']
            matches = [p for p in participants
                       if sorted(normalized(p['name']).split()) == ['иликаева', 'ксения']
                       and p['status'] != 'выбыл']
            if len(matches) != 1 or str(matches[0]['vkId']) != str(peer):
                return True
        actual = verified_message(message, token, peer)
        if not actual:
            return True
        cid = actual['conversation_message_id']
        text = str(actual.get('text') or '').strip()
        text = reminder_button_command(actual, text)
        match = REMINDER_ACTION.fullmatch(text)
        selection = REMINDER_SELECT.fullmatch(text)
        if normalized(text) != REMINDER_COMMAND and not match and not selection:
            return True
        with GoogleDraftStore(peer, '_DebtorReminders').locked() as tx:
            state = dict(tx.state)
            if cid <= state.get('last_cid', 0):
                return True
            if state.get('phase') == 'sending':
                if not match or match[1].lower() != 'отправить пинок' or match[2].lower() != state['nonce']:
                    reply('Отправка уже началась. Проверь её кнопкой под предыдущим черновиком.', cid)
                    return True
            elif not match and not selection:
                nonce = uuid.uuid4().hex[:12]
                tx.save(dict(phase='select', last_cid=cid, nonce=nonce, expires=time.time() + TTL))
                buttons = [[reminder_button(label, nonce)]
                           for label in (*REMINDER_GROUPS, 'Обе группы')]
                reply('Кому напомнить об отчёте?', f'{nonce}:select',
                      keyboard={'inline': True, 'buttons': buttons})
                return True
            elif selection:
                if (state.get('phase') != 'select' or selection[2].lower() != state.get('nonce')
                        or time.time() > state['expires']):
                    reply('Этот выбор устарел. Напиши «Пни должников» заново.', cid)
                    return True
                selected = REMINDER_SELECTIONS[selection[1].lower()]
                stats = stats_get()
                groups = [group if i in selected else {} for i, group in enumerate(
                    reminder_groups(stats, vk_get_chat_members(TARGET)))]
                if not any(groups):
                    tx.save({'phase': 'closed', 'last_cid': cid})
                    reply('В выбранных группах никого нет.', cid)
                    return True
                state = dict(phase='preview', last_cid=cid, nonce=uuid.uuid4().hex[:12],
                             week=stats['currentWeek']['start'], groups=groups,
                             selected=selected, texts=list(REMINDER_TEXTS), expires=time.time() + TTL)
                tx.save(state)
                reminder_preview(reply, state)
                return True
            elif (state.get('phase') != 'preview' or match[2].lower() != state.get('nonce')
                    or time.time() > state['expires']):
                reply('Этот черновик закрыт или устарел. Напиши «Пни должников» заново.', cid)
                return True

            action = match[1].lower()
            if action == 'отменить пинок':
                tx.save({'phase': 'closed', 'last_cid': cid})
                reply('Напоминание отменено.', cid)
                return True
            if action.startswith('правка'):
                body = (match[3] or '').strip()
                if not body or len(body) > 500 or re.search(r'[@\[\]]', body):
                    reply('Пришли текст до 500 символов без упоминаний. Имена бот добавит сам.', cid)
                    return True
                group_index = int(action == 'правка ноль')
                if not state['groups'][group_index]:
                    reply('В черновике нет получателей для этой правки.', cid)
                    return True
                state['texts'][group_index] = body
                state.update(nonce=uuid.uuid4().hex[:12], last_cid=cid)
                tx.save(state)
                reminder_preview(reply, state)
                return True

            if state['phase'] == 'preview':
                stats = stats_get()
                if stats['currentWeek']['start'] != state['week']:
                    tx.save({'phase': 'closed', 'last_cid': cid})
                    reply('Неделя сменилась. Напиши «Пни должников» заново.', cid)
                    return True
                fresh = reminder_groups(stats, vk_get_chat_members(TARGET))
                groups = [{vk_id: name for vk_id, name in approved.items() if vk_id in current}
                          for approved, current in zip(state['groups'], fresh)]
                if not any(groups):
                    tx.save({'phase': 'closed', 'last_cid': cid})
                    reply('В согласованном списке больше никого нет. Сообщение не отправлено.', cid)
                    return True
                state.update(phase='sending', messages=reminder_messages(groups, state['texts']))
                tx.save(state)
            for index, body in enumerate(state['messages']):
                send(TARGET, body, random_id=f'reminder-post:{peer}:{state["nonce"]}:{index}')
            tx.save({'phase': 'closed', 'last_cid': cid})
            reply('🦉 Напоминание отправлено в «Сычиную охоту».', cid)
    except Exception:
        logging.exception('DEBTOR_REMINDER_OPERATION_FAILED')
        reply('Действие не подтверждено. Повтори команду или нажми ту же кнопку чуть позже.',
              f'error:{message.get("id")}')
    return True
