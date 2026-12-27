#!/usr/bin/env python3
"""OFC Scoreboard recognizer: фото стола -> JSON с раскладами игроков.

HTTP-сервис (127.0.0.1:8101), вызывается из приложения через nginx /api/recognize.
Пайплайн: gemini-3.6-flash читает всё фото одним запросом (все расклады и все карты
с координатами, P_WHOLE), линии 3/5/5 восстанавливает cards_to_lines. ~5 с, ~0.2 ₽.
Фолбэк (если быстрый путь не дал 13 карт): gemini-3.1-pro-preview — bbox раскладов
+ кроп на каждого (P_BBOX/P_CARDS).
Картинки режутся PIL'ом; внешний запрос — только к RouterAI (OpenAI-совместимый chat/completions).
"""
import base64
import io
import json
import math
import os
import re
import sys
import socket
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

ENV_PATH = os.path.expanduser('~/.hermes/.env')
KEY_NAME = 'HERMES_CUSTOM_ROUTERAI_API_KEY'
BASE = 'https://routerai.ru/api/v1'
MODEL = 'google/gemini-3.6-flash'                 # быстрая: всё фото одним запросом (~5 с)
MODEL_PRO = 'google/gemini-3.1-pro-preview'        # фолбэк: bbox + кропы (медленно, дорого)
MAX_BODY = 16 * 1024 * 1024
LOG_PATH = os.path.expanduser('~/.hermes/state/ofc-recognize.log')
ASK_SEM = threading.Semaphore(4)   # одновременно к RouterAI — не больше 4 запросов
ASK_ATTEMPTS = 3                   # повторы при сетевой ошибке/429/5xx


def log_event(rec):
    """Журнал распознаваний (JSONL): время, расклады, предупреждения, длительность, стоимость."""
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        rec = dict(rec, ts=time.strftime('%Y-%m-%d %H:%M:%S'))
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


NAMES_PATH = os.path.expanduser('~/.hermes/state/ofc-names.json')
STATE_PATH = os.path.expanduser('~/.hermes/state/ofc-state.json')
STATE_LOCK = threading.Lock()
NAMES_LOCK = threading.Lock()

P_BBOX = """Фото стола для китайского покера (OFC). На фото 2–8 игроков, у каждого 13 карт в три линии (верх 3, средняя 5, нижняя 5).
Найди всех игроков с раскладом и верни координаты прямоугольника, охватывающего все карты каждого игрока (все три линии).
Лишние предметы на фото — фишки, купюры, стаканы, телефоны, часы, руки, посторонние карты и колоды вне раскладов — игнорируй: в ответ попадают только расклады по 13 карт.
Ответь ТОЛЬКО JSON:
{"players":[{"position":"top|bottom|left|right","bbox":[x0,y0,x1,y1]}]}
bbox — целые числа от 0 до 1000 (тысячные доли ширины и высоты фото): [левый, верхний, правый, нижний].
Верни один элемент на игрока, без пропусков и повторов; число игроков на фото — от 2 до 8."""

P_CARDS = """На кропе — 13 карт одного игрока в китайский покер (OFC). Для каждой карты укажи её значение и координаты центра карты в долях изображения: x — слева направо 0..1, y — сверху вниз 0..1.
Лишние предметы в кадре (фишки, посторонние карты, колоды, руки, стаканы) игнорируй — нужны только 13 карт расклада.
Ответь ТОЛЬКО JSON: {"cards":[{"c":"Ah","x":0.12,"y":0.34}, ...]} — ровно 13 карт расклада.
Обозначение карт: ранг 2,3,4,5,6,7,8,9,T,J,Q,K,A + масть s=пики, h=червы, d=бубны, c=трефы (пример "Ah" — туз червей, "Td" — десятка бубен).
Карты могут быть повёрнуты — читай индекс (ранг и масть) в углу карты; координаты — центр именно этой карты.
Если карту не видно/не читается — "c":"??"."""

SUIT_SYMBOLS = {'♠': 's', '♥': 'h', '♦': 'd', '♣': 'c'}

# Всё фото одним запросом: модель сразу отдаёт расклады и карты с координатами.
# Линии 3/5/5 восстанавливает cards_to_lines (просить линии напрямую ненадёжно).
P_WHOLE = """Фото стола для китайского покера (OFC). На фото 1–8 раскладов (обычно один), у каждого 13 карт в три линии (верх 3, средняя 5, нижняя 5).
Для каждого расклада: укажи позицию (top|bottom|left|right), bbox всех карт расклада и перечисли все 13 карт с координатами центра карты в тысячных долях фото (x — слева направо 0..1000, y — сверху вниз 0..1000).
Лишние предметы (фишки, колоды, руки, стаканы) игнорируй.
Ответь ТОЛЬКО JSON:
{"players":[{"position":"bottom","bbox":[x0,y0,x1,y1],"cards":[{"c":"Ah","x":120,"y":340}, ...]}]}
Обозначение карт: ранг 2..9,T,J,Q,K,A + масть s/h/d/c (пример "Th"). Ровно 13 карт на игрока."""


def api_key():
    with open(ENV_PATH, encoding='utf-8') as f:
        for line in f:
            if line.startswith(KEY_NAME + '='):
                return line.split('=', 1)[1].strip().strip('"').strip("'")
    raise RuntimeError('нет ключа ' + KEY_NAME + ' в ' + ENV_PATH)


def norm_card(c):
    """'10h'/'10♥'/'Th'/'th' -> 'Th'. Непонятное -> '??'."""
    if not isinstance(c, str):
        return '??'
    s = c.strip().replace(' ', '')
    for sym, letter in SUIT_SYMBOLS.items():
        s = s.replace(sym, letter)
    s = s.upper().replace('10', 'T')
    if len(s) > 2 and s[-1] in 'SHDC':
        s = s[0] + s[-1]
    if len(s) == 3 and s[0] == '1' and s[1] == '0':
        s = 'T' + s[2]
    if len(s) < 2:
        return '??'
    rank, suit = s[0], s[-1].lower()
    if rank not in '23456789TJQKA' or suit not in 'shdc':
        return '??'
    if rank == '1':
        return '??'
    return rank + suit


def norm_line(arr, need):
    if not isinstance(arr, list):
        arr = []
    out = [norm_card(x) for x in arr]
    # Do not let missing cards become plausible-looking placeholder entries.
    return [c for c in out if c != '??']


def parse_cards_xy(txt):
    """Разбор ответа модели: {"cards":[{"c":"Ah","x":0.1,"y":0.2}, ...]} -> [(card, x, y), ...]."""
    obj = parse_json(txt)
    arr = obj.get('cards') if isinstance(obj, dict) else None
    if not isinstance(arr, list):
        raise ValueError('в ответе нет списка cards')
    out = []
    for it in arr:
        if not isinstance(it, dict):
            continue
        try:
            x = float(it.get('x')); y = float(it.get('y'))
        except Exception:
            continue
        card = norm_card(it.get('c'))
        if card == '??':
            continue
        out.append((card, x, y))
    return out


def cards_to_lines(cards):
    """13 карт с координатами -> линии 3/5/5: ищем направление, по которому точки делятся на полосы."""
    if len(cards) != 13:
        raise ValueError('получено %d карт вместо 13' % len(cards))
    pts = [(c[1], c[2]) for c in cards]
    best = None
    for deg in range(0, 180, 3):
        th = math.radians(deg)
        nx, ny = math.cos(th), math.sin(th)
        order = sorted(range(len(pts)), key=lambda i: pts[i][0] * nx + pts[i][1] * ny)
        for rev in (False, True):
            o = order[::-1] if rev else order
            pr = [pts[i][0] * nx + pts[i][1] * ny for i in o]
            ss = 0.0
            for a, b in ((0, 3), (3, 8), (8, 13)):
                seg = pr[a:b]
                m = sum(seg) / len(seg)
                ss += sum((v - m) ** 2 for v in seg)
            if best is None or ss < best[0]:
                best = (ss, o)
    o = best[1]
    g3, g5a, g5b = o[:3], o[3:8], o[8:]
    return {
        'top': [cards[i][0] for i in g3],
        'mid': [cards[i][0] for i in g5a],
        'bot': [cards[i][0] for i in g5b],
    }


def ask(content_blocks, max_tokens=4000, timeout=240, temperature=0, model=None):
    body = {'model': model or MODEL, 'max_tokens': max_tokens, 'temperature': temperature,
            'messages': [{'role': 'user', 'content': content_blocks}]}
    payload = json.dumps(body).encode()
    d = None
    last = None
    for attempt in range(1, ASK_ATTEMPTS + 1):
        try:
            with ASK_SEM:                      # не больше 4 запросов к RouterAI разом
                req = urllib.request.Request(BASE + '/chat/completions', data=payload,
                                             headers={'Authorization': 'Bearer ' + api_key(),
                                                      'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    d = json.load(r)
            break
        except Exception as e:
            last = e
            log_event({'event': 'ask_error', 'attempt': attempt,
                       'error': '%s: %s' % (type(e).__name__, e)})
            if attempt < ASK_ATTEMPTS:
                time.sleep(2.0 * attempt)
    if d is None:
        raise last
    msg = d['choices'][0]['message']
    txt = msg.get('content') or msg.get('reasoning_content') or ''
    cost = (d.get('usage') or {}).get('cost') or 0
    return txt, cost


def parse_json(txt):
    """Разбор JSON из ответа модели. Терпимый: flash-lite/3.6 иногда роняют кавычку
    в ключе ("x":314,y":236) или оборачивают в ```json — тогда достаём карты регуляркой."""
    m = re.search(r'\{.*\}', txt, re.S)
    if not m:
        raise ValueError('в ответе модели нет JSON')
    s = re.sub(r'```(?:json)?', '', m.group(0)).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    cards = re.findall(r'"c"\s*:\s*"([^"]{2,3})"\s*,\s*"?x"?\s*:\s*(\d+(?:\.\d+)?)\s*,\s*"?y"?\s*:\s*(\d+(?:\.\d+)?)', txt)
    if not cards:
        raise ValueError('в ответе модели битый JSON')
    pos = re.search(r'"position"\s*:\s*"(\w+)"', txt)
    bb = re.search(r'"bbox"\s*:\s*\[([^\]]+)\]', txt)
    bbox = None
    if bb:
        try:
            bbox = [float(v) for v in bb.group(1).split(',')]
        except Exception:
            bbox = None
    return {'players': [{'position': pos.group(1) if pos else 'bottom', 'bbox': bbox,
                         'cards': [{'c': c, 'x': float(x), 'y': float(y)} for c, x, y in cards]}]}


def img_block(im, max_side=1400):
    im = im.copy()
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.save(buf, format='JPEG', quality=88)
    return {'type': 'image_url',
            'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()}}


def _bbox_pct(vals, model_w=None, model_h=None):
    """bbox модели (доли / проценты / тысячные / пиксели) -> [x0,y0,x1,y1] в процентах 0..100."""
    try:
        vals = [float(v) for v in vals]
    except Exception:
        return []
    if len(vals) != 4:
        return []
    mx, my = max(vals[0], vals[2]), max(vals[1], vals[3])
    if mx <= 1.0 and my <= 1.0:
        vals = [v * 100.0 for v in vals]
    elif mx <= 100.0 and my <= 100.0:
        pass
    elif mx <= 1000.0 and my <= 1000.0:
        vals = [v / 10.0 for v in vals]
    elif model_w and model_h:
        vals = [vals[0] * 100.0 / model_w, vals[1] * 100.0 / model_h,
                vals[2] * 100.0 / model_w, vals[3] * 100.0 / model_h]
    else:
        return []
    vals = [max(0.0, min(100.0, v)) for v in vals]
    return [round(v, 1) for v in vals]


def _issues(pls, deck_limit):
    """Индексы раскладов с '??' или с дублем карты сверх лимита колод."""
    copies, bad = {}, set()
    for i, pl in enumerate(pls):
        for c in pl['top'] + pl['mid'] + pl['bot']:
            if c == '??':
                bad.add(i)
                continue
            copies.setdefault(c, []).append(i)
    for owners in copies.values():
        if len(owners) > deck_limit:
            bad.update(owners)
    return bad


def _whole_players(im, temperature=0):
    """Один запрос: все расклады и все карты с координатами (P_WHOLE)."""
    txt, c = ask([{'type': 'text', 'text': P_WHOLE}, img_block(im, 1200)],
                 max_tokens=8000, temperature=temperature)
    obj = parse_json(txt)
    players = obj.get('players') if isinstance(obj, dict) else None
    out = []
    for p in (players or [])[:MAX_SEATS]:
        if not isinstance(p, dict):
            continue
        pos = p.get('position') or '?'
        cards = []
        for it in (p.get('cards') or []):
            if not isinstance(it, dict):
                continue
            try:
                x, y = float(it.get('x')), float(it.get('y'))
            except Exception:
                continue
            card = norm_card(it.get('c'))
            if card == '??':
                continue
            cards.append((card, x, y))
        lines = None
        if len(cards) == 13:
            try:
                lines = cards_to_lines(cards)
            except Exception:
                lines = None
        out.append({'position': pos, 'lines': lines, 'bbox': _bbox_pct(p.get('bbox') or [])})
    return out, c


def recognize(raw_jpeg):
    t0 = time.time()
    im = Image.open(io.BytesIO(raw_jpeg)).convert('RGB')
    # EXIF-поворот
    try:
        from PIL import ImageOps
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    cost = 0.0
    warnings = []

    # 1) Быстрый путь: всё фото одним запросом (обычно ~5 с и ~0.2 ₽ вместо 45–60 с и 4 ₽).
    #    Вторая попытка — с temperature 0.35: чтение недетерминировано.
    for attempt in range(2):
        try:
            pls, c = _whole_players(im, temperature=(0 if attempt == 0 else 0.35))
        except Exception as e:
            log_event({'event': 'whole_error', 'attempt': attempt + 1,
                       'error': '%s: %s' % (type(e).__name__, e)})
            warnings.append('быстрый путь, попытка %d: %s' % (attempt + 1, e))
            continue
        cost += c
        if not pls:
            warnings.append('быстрый путь: расклады не найдены')
            continue
        result = [{'position': p['position'], 'top': p['lines']['top'], 'mid': p['lines']['mid'],
                   'bot': p['lines']['bot'], 'bbox': p['bbox']}
                  for p in pls if p['lines']]
        if len(result) != len(pls):
            warnings.append('быстрый путь: не у всех раскладов 13 карт')
            continue
        deck_limit = 2 if len(result) > 4 else 1
        if not _issues(result, deck_limit):
            return {'ok': True, 'players': result, 'warnings': sorted(set(warnings)), 'path': 'whole',
                    'seconds': round(time.time() - t0, 1), 'cost': round(cost, 2)}

    # 2) Фолбэк: bbox всех раскладов + кроп на каждого (pro-модель) — медленно, но проверено.
    result, c2, w2 = _recognize_crops(im)
    cost += c2
    warnings += w2
    return {'ok': True, 'players': result, 'warnings': sorted(set(warnings)), 'path': 'crops',
            'seconds': round(time.time() - t0, 1), 'cost': round(cost, 2)}


def _recognize_crops(im):
    """Старый путь: bbox всех раскладов (pro) + кроп на каждого + ретраи дублей."""
    W, H = im.size
    cost = 0.0
    warnings = []

    txt, c = ask([{'type': 'text', 'text': P_BBOX}, img_block(im, 1200)], model=MODEL_PRO)
    cost += c
    boxes = parse_json(txt)
    players = boxes.get('players') or []
    if not players:
        warnings.append('модель не нашла ни одного расклада')
    elif len(players) > MAX_SEATS:
        warnings.append('найдено раскладов больше %d: %d' % (MAX_SEATS, len(players)))

    # Кропы всех раскладов читаем параллельно: раньше 1 bbox + N кропов шли
    # последовательно, и при 4 игроках один прогон занимал минуты.
    jobs = []
    scale = min(1.0, 1200.0 / max(W, H))
    model_w, model_h = W * scale, H * scale
    for p in players:
        pos = p.get('position') or '?'
        b = p.get('bbox') or []
        if len(b) != 4:
            warnings.append('нет bbox у ' + str(pos))
            continue
        vals = _bbox_pct(b, model_w, model_h)
        if not vals:
            warnings.append('плохой bbox у ' + str(pos))
            continue
        x0, y0, x1, y1 = [v / 100.0 for v in vals]
        if x1 <= x0 or y1 <= y0:
            warnings.append('плохой bbox у ' + str(pos))
            continue
        padx, pady = (x1 - x0) * 0.06, (y1 - y0) * 0.06
        box = (int(max(0.0, x0 - padx) * W), int(max(0.0, y0 - pady) * H),
               int(min(1.0, x1 + padx) * W), int(min(1.0, y1 + pady) * H))
        jobs.append((pos, vals, box))

    def read_one(job):
        pos, vals, box = job
        crop = im.crop(box)
        ct, c2 = ask([{'type': 'text', 'text': P_CARDS}, img_block(crop, 1400)], model=MODEL_PRO)
        warn = None
        try:
            lines = cards_to_lines(parse_cards_xy(ct))
        except Exception as e:
            warn = 'не разобрал расклад у ' + str(pos) + ': ' + str(e)
            lines = {'top': ['??'] * 3, 'mid': ['??'] * 5, 'bot': ['??'] * 5}
        return {'ent': {
                    'position': pos,
                    'top': lines['top'],
                    'mid': lines['mid'],
                    'bot': lines['bot'],
                    'bbox': [round(v, 1) for v in vals],
                }, 'warn': warn, 'cost': c2}

    outs = []
    if jobs:
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
            outs = list(ex.map(read_one, jobs))
    result = []
    for o in outs:
        if o['warn']:
            warnings.append(o['warn'])
        cost += o['cost']
        result.append(o['ent'])

    # До 4 игроков используется одна колода, при 5–8 — две; повтор карты
    # сверх этого лимита (включая внутри одной руки) требует повторного чтения.
    deck_limit = 2 if len(result) > 4 else 1

    bad = _issues(result, deck_limit)
    if bad:
        def retry_one(i):
            ent = result[i]
            b = ent['bbox']
            x0, y0, x1, y1 = [float(v) / 100.0 for v in b]
            padx, pady = (x1 - x0) * 0.06, (y1 - y0) * 0.06
            box = (int(max(0.0, x0 - padx) * W), int(max(0.0, y0 - pady) * H),
                   int(min(1.0, x1 + padx) * W), int(min(1.0, y1 + pady) * H))
            if box[2] <= box[0] or box[3] <= box[1]:
                return i, None, 0.0
            crop = im.crop(box)
            others = sorted({c for j, pl in enumerate(result) if j != i
                             for c in pl['top'] + pl['mid'] + pl['bot'] if c != '??'})
            hint = P_CARDS + '\nУ других игроков уже есть карты: ' + ', '.join(others) + \
                ' — этих карт в данной руке быть не может.'
            ct, c2 = ask([{'type': 'text', 'text': hint}, img_block(crop, 1400)],
                         temperature=0.35, model=MODEL_PRO)
            try:
                cand = cards_to_lines(parse_cards_xy(ct))
            except Exception:
                cand = None
            return i, cand, c2

        with ThreadPoolExecutor(max_workers=min(4, len(bad))) as ex:
            retries = list(ex.map(retry_one, sorted(bad)))
        for i, cand, c2 in retries:
            cost += c2
            if not cand:
                continue
            trial = [dict(x) for x in result]
            trial[i].update(cand)
            if len(_issues(trial, deck_limit)) < len(_issues(result, deck_limit)):
                result[i].update(cand)

    # проверки: дубли сверх доступных колод и '??'
    seen = {}
    for i, pl in enumerate(result):
        allc = pl['top'] + pl['mid'] + pl['bot']
        for card in allc:
            if card == '??':
                warnings.append('непрочитанная карта у ' + pl['position'])
                continue
            seen.setdefault(card, []).append(i)
    for card, owners in seen.items():
        if len(owners) > deck_limit:
            positions = ', '.join(result[i]['position'] for i in owners)
            warnings.append('дубль карты %s сверх лимита %d: %s' % (card, deck_limit, positions))

    return result, cost, warnings


def _hand_sig(h):
    if not isinstance(h, dict):
        return None
    return tuple(tuple(sorted(h.get(ln) or [])) for ln in ('top', 'mid', 'bot'))

def load_shared_state():
    try:
        with open(STATE_PATH, encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('rev'), int):
            return d
    except Exception:
        pass
    return {'rev': 0, 'state': None}


def _backup_state():
    """Копия предыдущей версии состояния — чтобы случайная порча/удаление не теряли серию."""
    try:
        with open(STATE_PATH, encoding='utf-8') as f:
            old = json.load(f)
        if not isinstance(old, dict) or not isinstance(old.get('rev'), int):
            return
        bdir = STATE_PATH + '.bak'
        os.makedirs(bdir, exist_ok=True)
        dst = os.path.join(bdir, 'rev-%06d.json' % old['rev'])
        if not os.path.exists(dst):
            tmp = dst + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(old, f, ensure_ascii=False)
            os.replace(tmp, dst)
        # оставляем 40 последних версий
        files = sorted(f for f in os.listdir(bdir) if f.startswith('rev-') and f.endswith('.json'))
        for f in files[:-40]:
            os.remove(os.path.join(bdir, f))
    except Exception:
        pass


def save_shared_state(obj):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    _backup_state()
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_PATH)


MAX_SEATS = 8
MIN_SEATS = 2


def shared_state_post(body):
    """Приём состояния от клиента с проверкой прав: игрок 0..7 меняет только свою руку, гость — чтение."""
    who = body.get('who')
    new_state = body.get('state')
    rev = body.get('rev')
    if not isinstance(new_state, dict):
        return 400, {'ok': False, 'error': 'нет state'}
    if not isinstance(who, int) or isinstance(who, bool) or not (0 <= who < MAX_SEATS):
        return 403, {'ok': False, 'error': 'гость — только просмотр'}
    with STATE_LOCK:
        cur = load_shared_state()
        if cur['rev'] != rev:
            return 409, {'ok': False, 'error': 'conflict', 'rev': cur['rev'], 'state': cur['state']}
        cur_state = cur.get('state') or {}
        cur_hands = (cur_state.get('cur') or {}).get('hands') or []
        new_hands = (new_state.get('cur') or {}).get('hands') or []
        if not (isinstance(new_hands, list) and MIN_SEATS <= len(new_hands) <= MAX_SEATS):
            return 400, {'ok': False, 'error': 'нужно 2..8 рук'}
        # ведущий: назначается игроком, пока не выбран; сменить его может только сам ведущий
        cur_host = cur_state.get('host')
        new_host = new_state.get('host')
        if new_host is not None and (not isinstance(new_host, int) or isinstance(new_host, bool) or not (0 <= new_host < MAX_SEATS)):
            return 400, {'ok': False, 'error': 'host — 0..7 или null'}
        if cur_state and cur_host is not None and cur_host != who and new_host != cur_host:
            return 403, {'ok': False, 'error': 'ведущего меняет только ведущий', 'rev': cur['rev'], 'state': cur_state}
        is_host = (cur_host == who)
        if cur_state and not is_host:
            if len(new_hands) != len(cur_hands):
                return 403, {'ok': False, 'error': 'число рук меняет только ведущий', 'rev': cur['rev'], 'state': cur_state}
            for j in range(max(len(new_hands), len(cur_hands))):
                if j == who:
                    continue
                old_hand = cur_hands[j] if j < len(cur_hands) else None
                new_hand = new_hands[j] if j < len(new_hands) else None
                if _hand_sig(old_hand) != _hand_sig(new_hand):
                    return 403, {'ok': False, 'error': 'нельзя менять чужой расклад', 'rev': cur['rev'], 'state': cur_state}
            protected = ('deals', 'closed', 'names', 'seats', 'profiles', 'startedAt', 'host', 'tgChat')
            if any(new_state.get(k) != cur_state.get(k) for k in protected):
                return 403, {'ok': False, 'error': 'эти поля меняет только ведущий', 'rev': cur['rev'], 'state': cur_state}
        # Защита от копий раунда: одна и та же раздача (те же карты и очки)
        # не может попасть в серию дважды, даже если сохраняли с двух устройств.
        if isinstance(new_state.get('deals'), list):
            def _deal_sig(d):
                if not isinstance(d, dict):
                    return None
                return json.dumps([bool(d.get('manual')), d.get('scores'), d.get('hands')], sort_keys=True)
            seen = set()
            cleaned = []
            for d in new_state['deals']:
                s = _deal_sig(d)
                if s and s in seen:
                    continue
                if s:
                    seen.add(s)
                cleaned.append(d)
            if len(cleaned) != len(new_state['deals']):
                new_state = dict(new_state)
                new_state['deals'] = cleaned
        cur['rev'] += 1
        cur['state'] = new_state
        save_shared_state(cur)
        return 200, {'ok': True, 'rev': cur['rev']}



def _lan_ip():
    """IP хоста в домашней сети — для QR, если дашборд открыт по localhost."""
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.settimeout(0.5)
        sk.connect(('192.168.1.1', 80))
        ip = sk.getsockname()[0]
        sk.close()
        if ip and not ip.startswith('127.'):
            return ip
    except Exception:
        pass
    return ''


def _public_url():
    """Публичный https-адрес дашборда: из env OFC_PUBLIC_URL или ~/.hermes/state/ofc-config.json
    ({"public_url": "https://..."}). По нему браузер может снимать стол сам, не отдавая кадр
    системной камере (secure context). Нет адреса — пустая строка."""
    u = os.environ.get('OFC_PUBLIC_URL', '').strip()
    if not u:
        try:
            with open(os.path.expanduser('~/.hermes/state/ofc-config.json'), encoding='utf-8') as f:
                u = (json.load(f).get('public_url') or '').strip()
        except Exception:
            u = ''
    return u if u.startswith('https://') else ''


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith('/api/health'):
            self._send(200, {'ok': True, 'service': 'ofc-recognizer', 'model': MODEL})
        elif self.path.startswith('/api/qr'):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            text = (q.get('text') or [''])[0][:300]
            if not text:
                self._send(400, {'ok': False, 'error': 'нет text'})
                return
            # если настроен публичный https-адрес — все QR ведут на него (ярлыки и гости)
            pub = _public_url()
            if pub:
                text = pub
            elif '://127.0.0.1' in text or '://localhost' in text:
                ip = _lan_ip()
                if ip:
                    text = re.sub(r'://(127\.0\.0\.1|localhost)(?=[:/]|$)', '://' + ip, text)
            try:
                import qrcode
                import qrcode.image.svg
                qr = qrcode.QRCode(image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
                qr.add_data(text)
                qr.make(fit=True)
                buf = io.BytesIO()
                qr.make_image().save(buf)
                data = buf.getvalue()
                self.send_response(200)
                self.send_header('Content-Type', 'image/svg+xml; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send(500, {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)})
        elif self.path.startswith('/api/info'):
            self._send(200, {'ok': True, 'lan_ip': _lan_ip(), 'public_url': _public_url()})
        elif self.path.startswith('/api/state'):
            d = load_shared_state()
            self._send(200, {'ok': True, 'rev': d['rev'], 'state': d['state']})
        elif self.path.startswith('/api/names'):
            names = None
            try:
                with NAMES_LOCK, open(NAMES_PATH, encoding='utf-8') as f:
                    names = json.load(f).get('names')
            except Exception:
                names = None
            if not (isinstance(names, list) and MIN_SEATS <= len(names) <= MAX_SEATS):
                names = None
            self._send(200, {'ok': True, 'names': names})
        else:
            self._send(404, {'ok': False, 'error': 'not found'})

    def do_POST(self):
        if self.path.startswith('/api/state'):
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > 1024 * 1024:
                self._send(400, {'ok': False, 'error': 'плохое тело'})
                return
            try:
                body = json.loads(self.rfile.read(n).decode('utf-8'))
            except Exception as e:
                self._send(400, {'ok': False, 'error': 'не JSON: %s' % e})
                return
            code, resp = shared_state_post(body)
            self._send(code, resp)
            return
        if self.path.startswith('/api/tg-send'):
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > 64 * 1024:
                self._send(400, {'ok': False, 'error': 'плохое тело'})
                return
            try:
                body = json.loads(self.rfile.read(n).decode('utf-8'))
                chat_id = str(body.get('chat_id') or '').strip()
                text = str(body.get('text') or '').strip()
                if not chat_id.lstrip('-').isdigit() or not text:
                    raise ValueError('нужен chat_id (число) и текст')
                tok = ''
                for p in ('/home/hermes/.hermes/secrets/tg_bot_token', os.environ.get('TG_BOT_TOKEN_FILE') or ''):
                    if p and os.path.exists(p):
                        tok = open(p, encoding='utf-8').read().strip()
                        break
                if not tok:
                    raise ValueError('нет токена бота')
                data = urllib.parse.urlencode({'chat_id': chat_id, 'text': text[:4000]}).encode()
                req = urllib.request.Request('https://api.telegram.org/bot%s/sendMessage' % tok, data=data)
                with urllib.request.urlopen(req, timeout=20) as r:
                    resp = json.loads(r.read().decode('utf-8'))
                if not resp.get('ok'):
                    raise ValueError(resp.get('description') or 'telegram error')
                self._send(200, {'ok': True})
            except Exception as e:
                self._send(502, {'ok': False, 'error': str(e)[:300]})
            return
        if self.path.startswith('/api/names'):
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > 64 * 1024:
                self._send(400, {'ok': False, 'error': 'плохое тело'})
                return
            try:
                body = json.loads(self.rfile.read(n).decode('utf-8'))
                names = body.get('names')
                if not (isinstance(names, list) and MIN_SEATS <= len(names) <= MAX_SEATS and all(isinstance(x, str) for x in names)):
                    raise ValueError('нужно 2..8 строк')
                names = [x.strip()[:40] or ('Игрок %d' % (i + 1)) for i, x in enumerate(names)]
                os.makedirs(os.path.dirname(NAMES_PATH), exist_ok=True)
                tmp = NAMES_PATH + '.tmp'
                with NAMES_LOCK:
                    with open(tmp, 'w', encoding='utf-8') as f:
                        json.dump({'names': names, 'saved': time.strftime('%Y-%m-%d %H:%M:%S')}, f, ensure_ascii=False)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, NAMES_PATH)
                self._send(200, {'ok': True, 'names': names})
            except Exception as e:
                self._send(400, {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)})
            return
        if not self.path.startswith('/api/recognize'):
            self._send(404, {'ok': False, 'error': 'not found'})
            return
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > MAX_BODY:
            self._send(413, {'ok': False, 'error': 'пустое или слишком большое фото (%d байт)' % n})
            return
        raw = self.rfile.read(n)
        t0 = time.time()
        try:
            res = recognize(raw)
        except Exception as e:
            log_event({'event': 'error', 'ip': self.client_address[0], 'bytes': len(raw),
                       'error': '%s: %s' % (type(e).__name__, e), 'wall': round(time.time() - t0, 1)})
            self._send(500, {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)})
            return
        log_event({'event': 'recognize', 'ip': self.client_address[0], 'bytes': len(raw),
                   'path': res.get('path'),
                   'players': len(res.get('players') or []),
                   'positions': [p.get('position') for p in (res.get('players') or [])],
                   'warnings': res.get('warnings') or [],
                   'seconds': res.get('seconds'), 'cost': res.get('cost'),
                   'wall': round(time.time() - t0, 1)})
        self._send(200, res)

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (time.strftime('%H:%M:%S'), fmt % args))


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8101
    srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    print('ofc-recognizer listening on 127.0.0.1:%d (model %s)' % (port, MODEL), flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()