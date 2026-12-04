"""Compact weekly distribution attachment for VK."""
from collections import Counter
from io import BytesIO
from math import ceil
import json
import logging
import time
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageDraw, ImageFont


def render_distribution(records):
    counts = Counter(record['fact'] for record in records if record.get('factEntered'))
    if not counts:
        return None
    buckets = sorted(counts.items())
    image = Image.new('RGB', (1000, 390), '#ffffff')
    draw = ImageDraw.Draw(image)
    try:
        title = ImageFont.truetype('DejaVuSans.ttf', 32)
        label = ImageFont.truetype('DejaVuSans.ttf', 23)
    except OSError:
        title = ImageFont.load_default(size=32)
        label = ImageFont.load_default(size=23)
    draw.text((24, 12), 'Распределение факта', font=title, fill='#292720')
    draw.text((74, 58), 'Сычиков', font=label, fill='#466f68')
    left, right, top, bottom = 74, 968, 100, 301
    tick = max(1, ceil(max(counts.values()) / 4))
    for i in range(5):
        y = bottom - i * (bottom - top) / 4
        draw.line((left, y, right, y), fill='#dedbd2', width=2)
        draw.text((left - 12, y), str(i * tick), font=label, fill='#466f68', anchor='rm')
    slot = (right - left) / len(buckets)
    bar_width = min(50, slot * .68)
    max_label = max(draw.textlength(str(value), font=label) for value, _ in buckets)
    spacing = max(1, ceil((max_label + 10) / slot))
    for index, (value, count) in enumerate(buckets):
        x = left + slot * (index + .5)
        y = bottom - count / (4 * tick) * (bottom - top)
        draw.rectangle((x - bar_width / 2, y, x + bar_width / 2, bottom), fill='#56857b')
        if slot >= 36:
            draw.text((x, y - 4), str(count), font=label, fill='#365b54', anchor='mb')
        if index == len(buckets) - 1 or (index % spacing == 0 and len(buckets) - 1 - index >= spacing):
            draw.text((x, bottom + 10), str(value), font=label, fill='#292720', anchor='mt')
    draw.text(((left + right) / 2, 369), 'Мышей', font=label, fill='#756f64', anchor='mm')
    output = BytesIO()
    image.save(output, 'PNG', optimize=True)
    return output.getvalue()


def upload_chart(peer_id, token, chart):
    deadline = time.monotonic() + 45

    def post(url, **kwargs):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise requests.Timeout('Stats chart upload deadline')
        response = requests.post(url, timeout=(min(3, remaining), min(10, remaining)), **kwargs)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError('Unexpected VK response')
        error = payload.get('error')
        if isinstance(error, dict):
            code = error.get('error_code')
            if code in (1, 6, 9, 10, 29):
                raise ValueError(f'Temporary VK API error {code}')
            raise RuntimeError(f'VK API error {code}')
        return payload

    def vk(method, **params):
        return post('https://api.vk.com/method/' + method,
                    data={'access_token': token, 'v': '5.199', **params}).get('response')

    output = BytesIO()
    with Image.open(BytesIO(chart)) as image:
        image.convert('RGB').save(output, 'JPEG', quality=92, optimize=True)

    for attempt in range(3):
        stage = 'get_upload_server'
        try:
            server_info = vk('photos.getMessagesUploadServer', peer_id=peer_id)
            if not isinstance(server_info, dict) or not server_info.get('upload_url'):
                raise ValueError('Missing VK upload URL')
            url = server_info['upload_url']
            if not isinstance(url, str) or urlsplit(url).scheme != 'https':
                raise ValueError('VK upload URL must use HTTPS')
            stage = 'upload'
            uploaded = post(url,
                            files={'photo': ('statistics.jpg', output.getvalue(), 'image/jpeg')})
            server, photo, upload_hash = (uploaded.get(key) for key in ('server', 'photo', 'hash'))
            if isinstance(photo, (list, dict)):
                photo = json.dumps(photo, separators=(',', ':'))
            if not server or not upload_hash or not isinstance(photo, str) or photo.strip() in ('', '[]', '{}', 'null'):
                raise ValueError('VK upload did not return a photo to save')
            stage = 'save'
            saved = vk('photos.saveMessagesPhoto', server=server, photo=photo, hash=upload_hash)
            if not isinstance(saved, list) or not saved or not isinstance(saved[0], dict):
                raise ValueError('VK returned no saved photo')
            photo = saved[0]
            if not photo.get('owner_id') or not photo.get('id'):
                raise ValueError('VK returned an incomplete photo identifier')
            access_key = photo.get('access_key')
            return f"photo{photo['owner_id']}_{photo['id']}" + (f'_{access_key}' if access_key else '')
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else None
            logging.warning('STATS_CHART_UPLOAD_FAILED stage=%s attempt=%s type=%s status=%s',
                            stage, attempt + 1, type(exc).__name__, status)
            retryable = isinstance(exc, (ValueError, requests.Timeout, requests.ConnectionError))
            retryable = retryable or status in (408, 429, 500, 502, 503, 504)
            remaining = deadline - time.monotonic()
            if not retryable or attempt == 2 or remaining <= 1:
                raise
            time.sleep(1)


def render_personal_progress(data):
    image = Image.new('RGB', (800, 340), '#ffffff')
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype('DejaVuSans.ttf', 21)
    except OSError:
        font = ImageFont.load_default(size=21)
    draw.text((28, 16), 'Мой прогресс', font=font, fill='#292720')
    left, right, top, bottom = 76, 760, 70, 270
    tick = max(1, ceil(max(value for _, plan, fact in data
                           for value in (plan, fact) if value is not None) / 4))
    for i in range(5):
        y = bottom - i * (bottom - top) / 4
        draw.line((left, y, right, y), fill='#dedbd2', width=2)
        draw.text((left - 10, y), str(i * tick), font=font, fill='#466f68', anchor='rm')
    slot = (right - left) / len(data)
    series = [(1, 'План', '#56857b'), (2, 'Факт', '#b15a38')]
    for column, label, color in series:
        previous = None
        for index, week in enumerate(data):
            value = week[column]
            if value is None:
                previous = None
                continue
            x = left + slot * (index + .5)
            y = bottom - value / (tick * 4) * (bottom - top)
            if previous:
                draw.line((*previous, x, y), fill=color, width=4)
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=color)
            previous = (x, y)
        x = 480 if column == 1 else 615
        draw.line((x, 31, x + 25, 31), fill=color, width=4)
        draw.text((x + 34, 31), label, fill='#292720', font=font, anchor='lm')
    label_step = max(1, ceil(72 / slot))
    last = len(data) - 1
    for index, (label, _, _) in enumerate(data):
        if index != last and (index % label_step or last - index < label_step):
            continue
        x = left + slot * (index + .5)
        draw.text((x, bottom + 14), label, font=font, fill='#292720', anchor='mt')
    output = BytesIO()
    image.save(output, 'PNG', optimize=True)
    return output.getvalue()
