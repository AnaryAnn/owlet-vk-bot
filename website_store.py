"""Прямая запись отчётов в Sheets после полного отключения Apps Script.

После неопределённой записи блокировка статистики требует проверки.
Для таблицы артефактов бот снимает блокировку, если её владелец не менялся
достаточно долго, чтобы ранее отправленная запись успела завершиться.
"""
import hashlib
import json
import logging
import os
import random
import re
import time
import threading
import uuid
from urllib.parse import quote
from contextlib import contextmanager
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import requests
from sheets_api import bounds, _session, _quote, _number, current_week, period_for, recent_period_weights, SHEET_ID, TIMEZONE, read_response

ARTIFACTS_ID = os.environ.get('ARTIFACTS_SPREADSHEET_ID',
    '1xpcRGO2i2nw6TAik3NskITxwAM6e7831LaSigDR3sRk')
LOCK_ID = 1937152401
LOCK_KEY = 'owlet_shared_write_v1'
STATS_LOCK_ID = 1937152402
STATS_LOCK_KEY = 'owlet_stats_write_v2'
STATS_LOCK_BOOK = os.environ.get('STATS_LOCK_SPREADSHEET_ID') or os.environ.get('QUEST_SPREADSHEET_ID') or ARTIFACTS_ID
BASE = 'https://sheets.googleapis.com/v4/spreadsheets/'
_STATS_WRITERS = threading.RLock()
_ARTIFACT_BONUS_LOCK = threading.Lock()
_ARTIFACT_BONUS_CACHE = None
_ARTIFACT_LOCK_OBSERVATIONS = {}
_ARTIFACT_OBSERVATIONS_LOCK = threading.Lock()
_DIGEST_LOCK_ID = 1937152403
_DIGEST_LOCK_KEY = 'owlet_digest_write_v1'
_DIGEST_LOCK_SWITCH_AT = time.monotonic() + 240
_ARTIFACT_WRITE_WINDOW = 45
# Sheets allows up to 180 seconds for one request. Allow additional time
# after the last possible write, including writes from a draining worker.
_ARTIFACT_STALE_AFTER = 240


class Busy(Exception):
    pass


class ArtifactLockBusy(Busy):
    pass


class Conflict(Exception):
    pass


class Uncertain(Exception):
    pass


def payload_values(data):
    if not isinstance(data, dict):
        raise ValueError('Ожидается объект JSON')
    name = data.get('name')
    report_id = data.get('requestId')
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        raise ValueError('Некорректный участник')
    if not isinstance(report_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{16,100}', report_id):
        raise ValueError('Некорректный requestId')
    numbers = []
    for key in ('plan', 'fact'):
        n = data.get(key)
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 0 <= n <= 1_000_000_000:
            raise ValueError('План и факт должны быть целыми неотрицательными числами')
        if int(n) != n:
            raise ValueError('План и факт должны быть целыми числами')
        numbers.append(int(n))
    return name.strip(), *numbers, 'website-' + report_id


def fingerprint(name, plan, fact):
    raw = json.dumps([name, plan, fact], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def cell(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {'userEnteredValue': {'numberValue': value}}
    return {'userEnteredValue': {'stringValue': str(value)}}


def update(sheet_id, row, column, values):
    return {'updateCells': {'start': {'sheetId': sheet_id, 'rowIndex': row,
                                     'columnIndex': column},
        'rows': [{'values': [cell(v) for v in values]}], 'fields': 'userEnteredValue'}}


def append(sheet_id, values):
    return {'appendCells': {'sheetId': sheet_id,
        'rows': [{'values': [cell(v) for v in values]}], 'fields': 'userEnteredValue'}}


class Sheets:
    def __init__(self, session):
        self.session = session
        self.uncertain = False
        self._artifact_write_deadline = None
        self._tabs_cache = {}

    def get(self, book, suffix='', **params):
        r = read_response(self.session, BASE + book + suffix, params=params, timeout=20)
        r.raise_for_status()
        return r.json()

    def batch(self, book, requests_list):
        if book == SHEET_ID and requests_list and all(
                set(w) <= {'updateCells', 'appendCells'} and len(w) == 1 for w in requests_list):
            return self._literal_batch(book, requests_list)
        if any(k in w for w in requests_list for k in ('addSheet', 'deleteSheet', 'updateSheetProperties')):
            self._tabs_cache.pop(book, None)
        return self._post(book, ':batchUpdate', {'requests': requests_list})

    def _post(self, book, suffix, payload, params=None):
        if (book == ARTIFACTS_ID and self._artifact_write_deadline is not None
                and time.monotonic() >= self._artifact_write_deadline):
            raise Busy('Истекло время записи в таблицу артефактов')
        try:
            kwargs = {'params': params} if params else {}
            r = self.session.post(BASE + book + suffix, json=payload, timeout=20, **kwargs)
        except requests.RequestException as exc:
            self.uncertain = True
            raise Uncertain('Результат записи требует проверки') from exc
        if r.status_code >= 500:
            self.uncertain = True
            raise Uncertain('Результат записи требует проверки')
        r.raise_for_status()
        return r.json()

    def _literal_batch(self, book, requests_list):
        """Allocate empty capacity, then commit data and its journal atomically.

        The caller holds the statistics lock. Never use values.append here:
        Google's logical-table detection can choose a different row/column.
        """
        def column(index):
            result = ''
            index += 1
            while index:
                index, remainder = divmod(index - 1, 26)
                result = chr(65 + remainder) + result
            return result
        prepared = []
        has_formula = False
        for request in requests_list:
            operation = request.get('updateCells') or request.get('appendCells')
            if operation.get('fields') != 'userEnteredValue' or not operation.get('rows'):
                return self._post(book, ':batchUpdate', {'requests': requests_list})
            rows = []
            for row in operation['rows']:
                cells = []
                for cell_data in row.get('values', []):
                    value = cell_data.get('userEnteredValue', {})
                    if set(value) - {'stringValue', 'numberValue', 'boolValue', 'formulaValue'}:
                        raise ValueError('Unsupported cell value')
                    has_formula |= 'formulaValue' in value
                    cells.append(value)
                rows.append(cells)
            prepared.append((operation, rows, 'appendCells' in request))
        tabs = {p['sheetId']: title for title, p in self.tabs(book).items()}
        data = []
        next_rows = {}
        required_rows = {}
        capacities = {}
        if any(is_append for _, _, is_append in prepared):
            grids = self.get(book, fields='sheets(properties(sheetId,gridProperties(rowCount,columnCount)))')
            properties = {s['properties']['sheetId']: s['properties']['gridProperties']
                          for s in grids.get('sheets', [])}
            capacities = {sid: props['rowCount'] for sid, props in properties.items()}
            for operation, _, is_append in prepared:
                if is_append:
                    sid = operation['sheetId']
                    title = tabs[sid]
                    if title not in next_rows:
                        grid = self.get(book, ranges=f"{_quote(title)}!A:{column(properties[sid]['columnCount'] - 1)}",
                                        includeGridData='true',
                                        fields='sheets(data(startRow,rowData(values(userEnteredValue))))')
                        next_rows[title] = max((block.get('startRow', 0) + index
                            for sheet in grid.get('sheets', []) for block in sheet.get('data', [])
                            for index, row in enumerate(block.get('rowData', []), 1)
                            if any(cell.get('userEnteredValue') for cell in row.get('values', []))),
                            default=0)
        for operation, rows, is_append in prepared:
            start = operation if is_append else operation['start']
            title = tabs[start['sheetId']]
            width = max(len(row) for row in rows)
            if not width:
                raise ValueError('Empty update')
            if is_append:
                row_index = next_rows[title]
                next_rows[title] += len(rows)
                col_index = 0
            else:
                row_index, col_index = start.get('rowIndex', 0), start.get('columnIndex', 0)
            next_rows[title] = max(next_rows.get(title, 0), row_index + len(rows))
            required_rows[start['sheetId']] = max(required_rows.get(start['sheetId'], 0), row_index + len(rows))
            values = []
            for row in rows:
                converted = []
                for cell_value in row:
                    value = next(iter(cell_value.values()), '')
                    if has_formula and isinstance(value, str) and 'formulaValue' not in cell_value:
                        value = "'" + value  # Preserve literal strings in USER_ENTERED mode.
                    converted.append(value)
                values.append(converted)
            data.append({'range': f'{_quote(title)}!{column(col_index)}{row_index+1}:'
                        f'{column(col_index+width-1)}{row_index+len(rows)}', 'values': values})
        if any(is_append for _, _, is_append in prepared):
            grow = [{'appendDimension': {'sheetId': sid, 'dimension': 'ROWS', 'length': end - capacities[sid]}}
                    for sid, end in required_rows.items() if end > capacities[sid]]
            if grow:
                self._post(book, ':batchUpdate', {'requests': grow})
        return self._post(book, '/values:batchUpdate',
            {'valueInputOption': 'USER_ENTERED' if has_formula else 'RAW', 'data': data})

    def values(self, book, ranges, formatted=False):
        if book == SHEET_ID:
            from sheets_api import read_value_ranges
            return [v.get('values', []) for v in read_value_ranges(
                self.session, book, ranges, formatted=formatted, timeout=20)]
        return [v.get('values', []) for v in self.get(book, '/values:batchGet',
            ranges=ranges, valueRenderOption='FORMATTED_VALUE' if formatted else 'UNFORMATTED_VALUE').get('valueRanges', [])]

    def tabs(self, book):
        if book not in self._tabs_cache:
            self._tabs_cache[book] = {s['properties']['title']: s['properties'] for s in self.get(book,
                fields='sheets(properties(sheetId,title))').get('sheets', [])}
        return self._tabs_cache[book]

    def ensure_tab(self, book, title, headers, hidden=True):
        tabs = self.tabs(book)
        if title in tabs:
            return tabs[title]['sheetId']
        used = {s['sheetId'] for s in tabs.values()}
        new_id = random.SystemRandom().randrange(1, 2**30)
        while new_id in used:
            new_id = random.SystemRandom().randrange(1, 2**30)
        self.batch(book, [{'addSheet': {'properties': {
            'sheetId': new_id, 'title': title, 'hidden': hidden}}},
            update(new_id, 0, 0, headers)])
        return new_id

    @contextmanager
    def locked(self, book, *, digest=False):
        if book == SHEET_ID:
            # A single worker can receive many report threads at once. Queue
            # locally instead of making them collide at the remote mutex.
            with _STATS_WRITERS:
                with self._locked_remote(book):
                    yield
        elif book == ARTIFACTS_ID:
            separate_digest = digest and time.monotonic() >= _DIGEST_LOCK_SWITCH_AT
            with self._locked_remote(book, recover_artifacts=True, digest=separate_digest):
                yield
        else:
            with self._locked_remote(book):
                yield

    def _recover_artifact_lock(self, lock_id, lock_key):
        metadata = self.get(ARTIFACTS_ID, fields='developerMetadata').get('developerMetadata', [])
        owner = next((item.get('metadataValue') for item in metadata
                      if item.get('metadataId') == lock_id and item.get('metadataKey') == lock_key), None)
        if not owner:
            return
        now = time.monotonic()
        with _ARTIFACT_OBSERVATIONS_LOCK:
            observation = _ARTIFACT_LOCK_OBSERVATIONS.get(lock_id)
            if not observation or observation[0] != owner:
                _ARTIFACT_LOCK_OBSERVATIONS[lock_id] = (owner, now)
                return
            if now - observation[1] < _ARTIFACT_STALE_AFTER:
                return
        self.batch(ARTIFACTS_ID, self._release_requests(lock_id, lock_key, owner))
        with _ARTIFACT_OBSERVATIONS_LOCK:
            if _ARTIFACT_LOCK_OBSERVATIONS.get(lock_id) == observation:
                _ARTIFACT_LOCK_OBSERVATIONS.pop(lock_id, None)
        logging.warning('ARTIFACT_LOCK_STALE_OWNER_RELEASED lock=%s', lock_key)

    @staticmethod
    def _release_requests(lock_id, lock_key, owner):
        return [{'deleteDeveloperMetadata': {'dataFilter': {
            'developerMetadataLookup': {'metadataId': lock_id,
                'metadataKey': lock_key, 'metadataValue': owner}}}}]

    @contextmanager
    def _locked_remote(self, book, recover_artifacts=False, digest=False):
        lock_id, lock_key = LOCK_ID, LOCK_KEY
        if digest:
            lock_id, lock_key = _DIGEST_LOCK_ID, _DIGEST_LOCK_KEY
        if book == SHEET_ID:
            book = STATS_LOCK_BOOK
            lock_id, lock_key = STATS_LOCK_ID, STATS_LOCK_KEY
            if book == SHEET_ID:
                raise ValueError('The statistics lock must use a separate workbook')
        started = time.monotonic() if recover_artifacts else None
        owner = str(uuid.uuid4())
        metadata = {'metadataId': lock_id, 'metadataKey': lock_key,
            'metadataValue': owner, 'location': {'spreadsheet': True}, 'visibility': 'DOCUMENT'}
        try:
            self.batch(book, [{'createDeveloperMetadata': {'developerMetadata': metadata}}])
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 400:
                try:
                    message = str(exc.response.json().get('error', {}).get('message', '')).lower()
                except (ValueError, TypeError, AttributeError):
                    message = ''
                # Точный отказ в создании уже существующего metadataId остаётся
                # конфликтом, даже если владелец успел отпустить замок до чтения.
                duplicate = (str(lock_id) in message and 'metadata' in message
                             and ('already exists' in message or 'already in use' in message))
                if not duplicate:
                    current = self.get(book, fields='developerMetadata').get('developerMetadata', [])
                    duplicate = any(m.get('metadataId') == lock_id and m.get('metadataKey') == lock_key
                                    for m in current)
                if duplicate:
                    if recover_artifacts:
                        self._recover_artifact_lock(lock_id, lock_key)
                        raise ArtifactLockBusy('Таблица артефактов занята удалённой записью') from exc
                    raise Busy('Таблица занята. Повторите запрос с тем же идентификатором') from exc
            raise
        if recover_artifacts:
            self._artifact_write_deadline = started + _ARTIFACT_WRITE_WINDOW
        try:
            yield
        finally:
            self._artifact_write_deadline = None
            # Keep uncertain writes isolated until their lock can safely be recovered.
            if not self.uncertain:
                release = self._release_requests(lock_id, lock_key, owner)
                # Retrying this owner-qualified deletion cannot remove a later
                # writer's lock, even if Google applies a delayed first delete.
                stats_release = lock_key == STATS_LOCK_KEY
                delays = (1, 3, 10, 30, 30) if stats_release else (.2, .4)
                for attempt in range(len(delays) + 1):
                    try:
                        self.batch(book, release)
                        self.uncertain = False
                        break
                    except (Uncertain, requests.HTTPError) as exc:
                        if isinstance(exc, requests.HTTPError) and not (
                                stats_release and exc.response is not None
                                and exc.response.status_code == 429):
                            raise
                        if attempt == len(delays):
                            raise
                        time.sleep(delays[attempt])


def recover_configured_stats_lock():
    expiry = os.environ.get('OWLET_STATS_UNLOCK_UNTIL')
    if not expiry or time.time() >= int(expiry):
        return

    def current_owner(api):
        entries = api.get(STATS_LOCK_BOOK, fields='developerMetadata').get('developerMetadata', [])
        return next((entry.get('metadataValue') for entry in entries
                     if entry.get('metadataId') == STATS_LOCK_ID
                     and entry.get('metadataKey') == STATS_LOCK_KEY), None)

    with _session(write=True) as session:
        owner = current_owner(Sheets(session))
    if not owner:
        logging.warning('STATS_LOCK_RECOVERY_ALREADY_FREE')
        return
    time.sleep(240)
    with _STATS_WRITERS, _session(write=True) as session:
        api = Sheets(session)
        if current_owner(api) == owner:
            api.batch(STATS_LOCK_BOOK, api._release_requests(STATS_LOCK_ID, STATS_LOCK_KEY, owner))
            logging.warning('STATS_LOCK_RECOVERY_RELEASED')
        else:
            logging.warning('STATS_LOCK_RECOVERY_OWNER_CHANGED')


def check_artifact_lock():
    if os.environ.get('OWLET_STATS_UNLOCK_UNTIL'):
        def recover():
            try:
                recover_configured_stats_lock()
            except Exception:
                logging.exception('STATS_LOCK_RECOVERY_FAILED')

        threading.Thread(target=recover, daemon=True, name='stats-lock-recovery').start()
    for attempt in range(21):
        try:
            with _session(write=True) as session:
                with Sheets(session).locked(ARTIFACTS_ID):
                    pass
            logging.warning('ARTIFACT_LOCK_STARTUP_OK')
            return
        except Busy:
            if attempt < 20:
                time.sleep(15)
        except (Uncertain, requests.RequestException):
            logging.exception('ARTIFACT_LOCK_STARTUP_CHECK_FAILED')
            if attempt < 20:
                time.sleep(15)
    logging.error('ARTIFACT_LOCK_STARTUP_STILL_BUSY')


def stamp():
    return datetime.now(ZoneInfo(TIMEZONE)).strftime('%d.%m.%Y %H:%M:%S')


def _journal(api):
    tab = api.ensure_tab(SHEET_ID, '_WebsiteReports', ['request_id', 'fingerprint', 'result_json'])
    rows = api.values(SHEET_ID, ["'_WebsiteReports'!A2:B"])[0]
    return tab, rows


def save_report(api, name, plan, fact, report_id, *, artifact_peer_id=None):
    with api.locked(SHEET_ID):
        journal_id, journal = _journal(api)
        digest = fingerprint(name, plan, fact)
        for i, row in enumerate(journal):
            if row and row[0] == report_id:
                if len(row) < 2 or row[1] != digest:
                    raise Conflict('requestId уже использован для других данных')
                saved = api.values(SHEET_ID, [f"'_WebsiteReports'!C{i + 2}"])[0]
                return json.loads(saved[0][0]), journal_id, i + 1
        week = current_week()
        tabs = api.tabs(SHEET_ID)
        participants = api.values(SHEET_ID, ["'Участники'!A2:C"])[0]
        found = [r for r in participants if r and str(r[0]).strip() == name]
        if len(found) != 1:
            raise ValueError('Участник не найден или имя неоднозначно')
        person = found[0]
        vk_id = str(person[1]).strip() if len(person) > 1 else ''
        if not vk_id.isdigit():
            raise ValueError('Участник должен иметь привязанный VK ID')
        if len(person) > 2 and str(person[2]).strip().lower() == 'выбыл':
            raise ValueError('Участник выбыл из беседы')
        title = week['sheetName']
        if title not in tabs:
            from native_storage import ensure_week
            ensure_week(api, participants)
            tabs = api.tabs(SHEET_ID)
        rows = api.values(SHEET_ID, [f'{_quote(title)}!A8:D'])[0]
        matches = [(i + 7, r) for i, r in enumerate(rows) if r and str(r[0]).strip() == name]
        if len(matches) > 1:
            raise Busy('Строка участника неоднозначна. Нужна синхронизация')
        index, old = matches[0] if matches else (None, [])
        previous_fact = _number(old[2]) if len(old) > 2 else 0
        previous_plan = _number(old[1]) if len(old) > 1 else 0
        changed = len(old) < 4 or not old[3] or previous_plan != plan or previous_fact != fact
        result = {'success': True, 'requestId': report_id, 'name': name, 'vkId': vk_id,
            'plan': plan, 'fact': fact, 'week': week, 'previousFact': previous_fact,
            'artifactEligible': fact > previous_fact, 'changed': bool(changed),
            'artifactStatus': 'pending' if fact > previous_fact else 'skipped',
            'notificationStatus': 'pending' if changed else 'skipped'}
        if result['artifactEligible']:
            result['weeklyArtifactBonus'] = True
            result['artifactChance'] = artifact_chance(plan, fact)
        if result['artifactEligible'] and artifact_peer_id:
            result['artifactPeerId'] = int(artifact_peer_id)
        journal_row = len(journal) + 1
        # Строка отчёта и защита от повтора — одна атомарная запись Google.
        cells = [plan, fact, stamp() if changed else old[3]]
        sheet_id = tabs[title]['sheetId']
        write = append(sheet_id, [name, *cells]) if index is None else update(sheet_id, index, 1, cells)
        api.batch(SHEET_ID, [write, append(journal_id, [report_id, digest, json.dumps(result, ensure_ascii=False)])])
        return result, journal_id, journal_row


RARITIES = [('обычный', 65, '⚪'), ('необычный', 22, '🟢'),
            ('редкий', 9, '🔵'), ('эпический', 3, '🟣'), ('легендарный', 1, '🟡')]


def artifact_chance(plan, fact, now=None):
    now = now or datetime.now(timezone.utc)
    local_date = now.astimezone(ZoneInfo(TIMEZONE)).date()
    first_increase = date(2026, 12, 29)
    season_end = date(2027, 4, 26)
    days_since_start = (min(local_date, season_end) - first_increase).days
    increases = max(0, days_since_start // 7 + 1)
    base_thousandths = 200 if fact >= plan else 100
    base = (base_thousandths + 15 * increases) / 1000
    end_setting = os.environ.get('ARTIFACT_BOOST_UNTIL')
    try:
        if end_setting is None:
            # The first campaign is scheduled for exactly 36 hours.
            start = datetime.fromisoformat('2026-11-22T06:50:00+00:00')
            end = datetime.fromisoformat('2026-11-23T18:50:00+00:00')
            multiplier = 2.0
        elif end_setting:
            start = datetime.min.replace(tzinfo=timezone.utc)
            end = datetime.fromisoformat(end_setting.replace('Z', '+00:00'))
            multiplier = float(os.environ.get('ARTIFACT_BOOST_MULTIPLIER', '2'))
        else:
            return base
        if end.tzinfo is None or not 1 <= multiplier < float('inf'):
            raise ValueError('Expected an expiry with timezone and a finite multiplier >= 1')
        return min(1.0, base * multiplier) if start <= now < end else base
    except ValueError:
        logging.error('ARTIFACT_BOOST_INVALID_CONFIG')
        return base


def log_artifact_result(report_id, result, *, replayed=False):
    if result.get('reason') == 'cooldown':
        outcome = 'cooldown'
    elif result.get('error'):
        outcome = 'catalog_error'
    else:
        outcome = 'dropped' if result.get('dropped') else 'not_dropped'
    logging.warning('ARTIFACT_ROLL_RESULT report_id=%s outcome=%s chance=%s card_id=%s replayed=%s',
                    report_id, outcome, result.get('chance'),
                    (result.get('artifact') or {}).get('id'), replayed)


def weekly_artifact_bonus_names(week):
    """Read the six completed calendar weeks outside the write locks."""
    global _ARTIFACT_BONUS_CACHE
    start = date.fromisoformat(week['start'])
    with _ARTIFACT_BONUS_LOCK:
        cached = _ARTIFACT_BONUS_CACHE
        if cached and cached[0] == start and time.monotonic() < cached[1]:
            return cached[2]

        with _session() as session:
            reader = Sheets(session)
            tabs = reader.tabs(SHEET_ID)
            weights = recent_period_weights(start)
            completed = [(period_for(date.fromisoformat(key))['sheetName'], slots, size)
                         for key, (slots, size) in weights.items()]
            completed = [(title, slots, size) for title, slots, size in completed if title in tabs]
            participants, goal_rows, *history = reader.values(SHEET_ID, [
                "'Участники'!A2:C", f"{_quote(week['sheetName'])}!B2",
                *(f'{_quote(title)}!A8:C' for title, _, _ in completed),
            ])

        active = {str(row[0]).strip() for row in participants if row and str(row[0]).strip()
                  and (len(row) < 3 or str(row[2]).strip().lower() != 'выбыл')}
        goal = _number(goal_rows[0][0]) if goal_rows and goal_rows[0] else 0
        facts = {}
        for rows, (_, slots, size) in zip(history, completed):
            weekly = {}
            duplicates = set()
            for row in rows:
                if len(row) >= 3 and str(row[2]).strip():
                    name = str(row[0]).strip()
                    if name in weekly:
                        duplicates.add(name)
                    elif name in active:
                        weekly[name] = _number(row[2])
            for name in weekly.keys() - duplicates:
                facts.setdefault(name, []).extend([weekly[name] / size] * slots)

        # Compare before rounding to the one decimal shown in the statistics.
        eligible = frozenset(name for name, values in facts.items()
                             if goal > 0 and sum(values) * len(active) >= goal * len(values))
        _ARTIFACT_BONUS_CACHE = (start, time.monotonic() + 300, eligible)
        return eligible


def artifact_drop(api, report, rng=None):
    rng = rng or random.SystemRandom()
    chance = report.get('artifactChance')
    if chance is None:
        chance = artifact_chance(report['plan'], report['fact'])
    if report.get('weeklyArtifactBonus') and report['name'] in weekly_artifact_bonus_names(report['week']):
        chance = min(1.0, chance * 2)
    with api.locked(ARTIFACTS_ID):
        log_id = api.ensure_tab(ARTIFACTS_ID, '_ArtifactDrops',
            ['report_id', 'timestamp', 'vk_id', 'name', 'plan', 'fact', 'chance', 'result_json'])
        logs = api.values(ARTIFACTS_ID, ["'_ArtifactDrops'!A2:H"])[0]
        last_roll = None
        stats_timezone = ZoneInfo(TIMEZONE)
        for row in reversed(logs):
            if row and row[0] == report['requestId']:
                result = json.loads(row[7])
                log_artifact_result(report['requestId'], result, replayed=True)
                return result
            if last_roll is None and len(row) >= 8 and str(row[2]).strip() == str(report['vkId']):
                if json.loads(row[7]).get('attempted', True):
                    last_roll = datetime.strptime(row[1], '%d.%m.%Y %H:%M:%S')
                    last_roll = last_roll.replace(tzinfo=stats_timezone).astimezone(timezone.utc)

        now = datetime.now(timezone.utc)
        roll_timestamp = now.astimezone(stats_timezone).strftime('%d.%m.%Y %H:%M:%S')
        if last_roll is not None and (now - last_roll).total_seconds() < 3600:
            result = {'success': True, 'attempted': False, 'dropped': False, 'reason': 'cooldown'}
            api.batch(ARTIFACTS_ID, [append(log_id, [report['requestId'], roll_timestamp, report['vkId'],
                report['name'], report['plan'], report['fact'], '', json.dumps(result, ensure_ascii=False)])])
            log_artifact_result(report['requestId'], result)
            return result
        result = {'success': True, 'attempted': True, 'dropped': False, 'chance': chance}
        writes = []
        if rng.random() < chance:
            roll = rng.random() * 100
            selected = RARITIES[-1]
            for item in RARITIES:
                roll -= item[1]
                if roll < 0:
                    selected = item
                    break
            inventory = api.tabs(ARTIFACTS_ID)
            ranges = ["'Артефакты'!A2:E"]
            if 'Инвентарь' in inventory:
                ranges.append("'Инвентарь'!A2:H")
            catalog, *inventory_rows = api.values(ARTIFACTS_ID, ranges)
            choices = [r for r in catalog if len(r) >= 3 and str(r[0]).strip() and str(r[2]).strip()
                and str(r[1]).strip().lower().replace('ё', 'е') == selected[0]]
            if not choices:
                result['error'] = 'Нет артефактов выбранной редкости'
                api.batch(ARTIFACTS_ID, [append(log_id, [report['requestId'], roll_timestamp,
                    report['vkId'], report['name'], report['plan'], report['fact'], chance,
                    json.dumps(result, ensure_ascii=False)])])
                log_artifact_result(report['requestId'], result)
                return result
            a = rng.choice(choices)
            if not inventory_rows:
                raise Busy('Лист «Инвентарь» ещё не создан')
            inventory_id = inventory['Инвентарь']['sheetId']
            rows = inventory_rows[0]
            found = [(i + 1, r) for i, r in enumerate(rows) if len(r) >= 3
                and str(r[0]).strip() == report['vkId'] and str(r[2]).strip() == str(a[0]).strip()]
            if len(found) > 1:
                raise Conflict('В инвентаре найдены неоднозначные строки')
            count = 1
            if found:
                index, old = found[0]
                count = int(_number(old[5])) + 1
                writes.append(update(inventory_id, index, 5, [count, old[6], stamp()]))
            else:
                writes.append(append(inventory_id, [report['vkId'], report['name'], str(a[0]),
                    str(a[2]), str(a[1]), 1, stamp(), stamp()]))
            result.update(dropped=True, artifact={'id': str(a[0]), 'name': str(a[2]),
                'rarity': str(a[1]), 'description': str(a[3]) if len(a) > 3 else '',
                'vkPhoto': str(a[4]) if len(a) > 4 else '', 'quantity': count,
                'emoji': selected[2], 'duplicate': bool(found)})
        writes.append(append(log_id, [report['requestId'], roll_timestamp, report['vkId'],
            report['name'], report['plan'], report['fact'], chance, json.dumps(result, ensure_ascii=False)]))
        api.batch(ARTIFACTS_ID, writes)
        log_artifact_result(report['requestId'], result)
        return result


def send_notification(report):
    message = f"🦉 Данные внесены через сайт!\n{report['name']}: план {report['plan']} 🐭, факт {report['fact']} 🐭"
    artifact = report.get('artifact', {}).get('artifact') or {}
    if artifact:
        message += f"\n\n{artifact.get('emoji', '✨')} Выпал артефакт: {artifact['name']}"
        if artifact.get('description'):
            message += '\n' + artifact['description']
    random_id = int.from_bytes(hashlib.sha256(report['requestId'].encode()).digest()[:4], 'big') & 0x7fffffff
    payload = {'access_token': os.environ.get('VK_TOKEN', ''), 'v': '5.199',
        'peer_id': 2000000002, 'random_id': random_id or 1, 'message': message}
    photo = artifact.get('vkPhoto', '')
    if re.fullmatch(r'photo-?\d+_\d+', photo):
        payload['attachment'] = photo
    r = requests.post('https://api.vk.com/method/messages.send', data=payload, timeout=12)
    r.raise_for_status()
    if 'error' in r.json():
        raise Busy('Не удалось отправить уведомление VK')


def submit_report(data):
    if os.environ.get('NATIVE_STORAGE_ENABLED', '').lower() != 'true':
        raise Busy('Полный переход на Python ещё не завершён')
    name, plan, fact, report_id = payload_values(data)
    with _session(write=True) as session:
        api = Sheets(session)
        report, journal_id, journal_row = save_report(api, name, plan, fact, report_id)
        try:
            # Не держим замок статистики при обращении к другой таблице.
            artifact = artifact_drop(api, report) if report['artifactStatus'] == 'pending' else None
            with api.locked(SHEET_ID):
                latest = api.values(SHEET_ID, [f"'_WebsiteReports'!C{journal_row + 1}"])[0]
                report = json.loads(latest[0][0])
                if report['artifactStatus'] == 'pending' and artifact is not None:
                    report['artifact'] = artifact
                    report['artifactStatus'] = 'done'
                    api.batch(SHEET_ID, [update(journal_id, journal_row, 2,
                        [json.dumps(report, ensure_ascii=False)])])
                if report['notificationStatus'] == 'pending':
                    send_notification(report)
                    report['notificationStatus'] = 'sent'
                    api.batch(SHEET_ID, [update(journal_id, journal_row, 2,
                        [json.dumps(report, ensure_ascii=False)])])
        except (Busy, Conflict, Uncertain, requests.RequestException, ValueError, KeyError):
            # Запись уже сохранена. Клиент может повторить тот же requestId.
            report['warning'] = 'Данные сохранены. Артефакт или уведомление ещё не подтверждены; повторите запрос.'
        return report
