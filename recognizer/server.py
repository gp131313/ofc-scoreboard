#!/usr/bin/env python3
"""OFC Scoreboard recognizer: фото стола -> JSON с раскладами игроков.

HTTP-сервис (по умолчанию 127.0.0.1:8101), вызывается из приложения через nginx /api/recognize.
Пайплайн: первая модель (claude-haiku-5.5) читает всё фото одним запросом (все расклады и все
карты с координатами, P_WHOLE), линии 3/5/5 восстанавливает cards_to_lines. ~8 с, ~0.04 ₽.
Если в раскладе дубль карты (одна колода) или не все 13 карт — лестница эскалации:
второй кадр серии -> другая модель (gemini-3.6-flash) -> кропы по bbox на gemini-3.1-pro-preview.
Масти после успеха перепроверяются вторым чтением всего фото другой моделью (gemini-3.1-flash-lite) и цветом пикселей.
Картинки режутся PIL'ом; внешний запрос — только к RouterAI (OpenAI-совместимый chat/completions).

Ключ: переменная окружения ROUTERAI_API_KEY или строка HERMES_CUSTOM_ROUTERAI_API_KEY
в файле OFC_ENV_FILE (по умолчанию ~/.hermes/.env). Состояние — OFC_STATE_DIR.
"""
import base64
import hashlib
import io
import json
import math
import os
import re
import secrets
import sys
import socket
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from card import render_series_card  # инфографика итогов серии для Telegram (Pillow)

ENV_PATH = os.environ.get('OFC_ENV_FILE') or os.path.expanduser('~/.hermes/.env')
KEY_NAME = os.environ.get('OFC_KEY_NAME') or 'HERMES_CUSTOM_ROUTERAI_API_KEY'
BASE = 'https://routerai.ru/api/v1'
MODEL = 'google/gemini-3.1-flash-lite'            # первая: Flash Lite — 2-3 с, 0.05-0.10 ₽; замер 30.12 на 3 живых фото: 13/13 на всех
MODEL_ALT = 'anthropic/claude-haiku-5.5'          # Haiku: в консилиуме больше не участвует (таймауты 18-60 с), оставлен для стенда/экспериментов
MODEL_VERIFY = '~google/gemini-flash-latest'      # проверка мастей: второе чтение всего фото (сильнее, но бывают 60-с таймауты)
MODEL_PRO = 'google/gemini-3.1-pro-preview'        # фолбэк: кропы на каждого (медленно, дорого)
MODEL_QWEN = 'qwen/qwen3.8-flash'                  # третья семья в консилиуме: замер 29.12 на synth_o1 — 13/13, 16.6 с, 0.10 ₽
CONSENSUS_MODELS = (MODEL, MODEL_VERIFY, MODEL_QWEN)  # консилиум: Flash Lite + Flash latest + Qwen. Haiku (MODEL_ALT) убран 30.12: таймауты 18-60 с
# Локальный голос с фермы (GPU0, Gemma 4 26B-A4B с mmproj): бесплатный третий голос на
# первой ступени — читает то же фото параллельно с облачной моделью (замер 29.12.2026:
# 5-8 с, 0 ₽, 13/13 на 4 из 7 вариантов synth_o1, ошибки только s<->c — цвет не различает,
# их решает кроп-переспрос). Ферма недоступна/ошибка — голос просто пропускается.
FARM_BASE = (os.environ.get('OFC_FARM_BASE') or 'http://192.168.1.221:8080/v1').rstrip('/')
FARM_MODEL = os.environ.get('OFC_FARM_MODEL') or 'gemma-4-26B_q4_0-it'
FARM_KEY_NAME = os.environ.get('OFC_FARM_KEY_NAME') or 'HERMES_CUSTOM_FARM_API_KEY'
FARM_TIMEOUT = int(os.environ.get('OFC_FARM_TIMEOUT') or 45)
FARM_TITLE = 'Ферма Gemma 4 26B'
MODEL_TITLES = {MODEL: 'Gemini 3.1 Flash Lite', MODEL_ALT: 'Claude Haiku 5.5',
                MODEL_VERIFY: 'Gemini Flash latest',
                MODEL_PRO: 'Gemini 3.1 Pro (кропы)', MODEL_QWEN: 'Qwen 3.8 Flash',
                'consensus': 'консилиум: Flash Lite + Flash latest + Qwen'}
CONSENSUS_TITLE = MODEL_TITLES['consensus']
# Сколько максимум может длиться одна ступень-консилиум (три голоса + кроп-переспросы).
# Без этого шаг тянулся 177 с (одна модель отвечала почти три минуты), дедлайн
# лестницы (120 с) истекал внутри ступени, и дальше — кропам Pro — путь был закрыт.
# Обычный консилиум: 20-55 с. Истёк бюджет — голоса/переспросы, что не успели,
# считаются не ответившими (карта уходит в спорные), ступень завершается.
CONSENSUS_BUDGET = 60
# У haiku-5.5 «мышление» включено по умолчанию (adaptive thinking) и при max_tokens съедает
# весь ответ: completion 3000-8000 токенов рассуждений, content пустой -> «в ответе модели
# нет JSON», 20-180 с и до 1 ₽ за фото. Чтению карт рассуждения не нужны: с
# reasoning.enabled=false обкатка 28.12 дала 13/13 на 6 вариантах фото (размытие, темно,
# jpeg q40, уменьшение), 2.4 с и 0.033 ₽ против 8-42 с и 0.08-0.20 ₽.
# У gemini рассуждения скрытые (в usage это completion_tokens, не reasoning_tokens) и
# параметр reasoning их не выключает — для gemini его не шлём (с ним ответы портятся).
REASONING_OFF = {MODEL_ALT: {'enabled': False}}
# Лестница эскалации: пока результат с проблемой ('??' или дубль сверх лимита колод),
# пробуем следующую ступень — до положительного результата или конца лестницы.
# Ступени: (режим, модель, temperature, подпись, второй_кадр).
# Если клиент прислал второй кадр серии — со 2-й ступени читаем его (другой момент,
# другой смаз/блик), иначе остаётся повтор с temperature.
def _tg_token():
    """токен бота из файла, указанного в TG_BOT_TOKEN_FILE (секрет в репозиторий не попадает)"""
    p = os.environ.get('TG_BOT_TOKEN_FILE') or ''
    if p and os.path.exists(p):
        return open(p, encoding='utf-8').read().strip()
    return ''


def _tg_send_photo(tok, chat_id, png, caption=''):
    """sendPhoto multipart-ом; True — Telegram принял. Исключение/False — пусть вызывающий решает."""
    import uuid
    boundary = '----ofc' + uuid.uuid4().hex
    parts = []
    fields = {'chat_id': chat_id}
    if caption:
        fields['caption'] = caption
    for k, v in fields.items():
        parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                      % (boundary, k, v)).encode('utf-8'))
    parts.append(('--%s\r\nContent-Disposition: form-data; name="photo"; filename="ofc-series.png"\r\n'
                  'Content-Type: image/png\r\n\r\n' % boundary).encode('utf-8'))
    parts.append(png)
    parts.append(('\r\n--%s--\r\n' % boundary).encode('utf-8'))
    body = b''.join(parts)
    req = urllib.request.Request('https://api.telegram.org/bot%s/sendPhoto' % tok, data=body,
                                 headers={'Content-Type': 'multipart/form-data; boundary=' + boundary})
    with urllib.request.urlopen(req, timeout=30) as r:
        resp = json.loads(r.read().decode('utf-8'))
    return bool(resp.get('ok'))


def _escalation_ladder(has_alt):
    # 29.12.2026 (решение владельца): первая ступень снова — одна модель на всё фото
    # (медиана 18 с и 0.17 ₽ против 24 с и 0.88 ₽ у консилиума); консилиум трёх
    # моделей остаётся второй ступенью — только когда первое чтение дало проблему.
    if has_alt:
        return [
            ('whole', MODEL, 0.0, 'одна модель читает всё фото', False, 14),
            ('consensus', 'consensus', 0.0, 'консилиум трёх моделей, второй кадр', True, 40),
            ('crops', MODEL_PRO, 0.0, 'кропы на каждого', False, 25),
            ('crops', MODEL_PRO, 0.0, 'кропы на каждого, второй кадр', True, 25),
        ]
    return [
        ('whole', MODEL, 0.0, 'одна модель читает всё фото', False, 14),
        ('consensus', 'consensus', 0.35, 'консилиум трёх моделей, повтор', False, 40),
        ('crops', MODEL_PRO, 0.0, 'кропы на каждого', False, 25),
        ('crops', MODEL_PRO, 0.4, 'кропы на каждого, повтор', False, 25),
    ]


def _ladder_steps(ladder):
    """Список ожидаемых шагов для клиента: номер, этап и человекочитаемое имя модели."""
    return [{'no': i + 1, 'label': label, 'model': MODEL_TITLES.get(model, model),
             'est': est, 'alt': use_alt}
            for i, (mode, model, temp, label, use_alt, est) in enumerate(ladder)]


# Второй кадр серии, присланный клиентом до основного фото (одноразово):
# 'd:<dev_id>' -> {'raw': bytes, 'ts': float}. При эскалации читаем его, а не тот же снимок.
LAST_ALT = {}
LAST_ALT_TTL = 90
# Сколько секунд максимум ждёт пользователь (решение владельца 30.12.2026): 30 с.
# Успели прочитать и эскалировать — отдаём результат; не успели — отдаём лучшее, что
# есть (с предупреждением), а остальное пользователь правит вручную или переснимает.
# Дедлайн действует на всё: таймаут первой ступени, бюджет консилиума, кропы и сверку мастей.
ESC_DEADLINE = 30
# Последние фото раскладов по месту (кто снимал): нужны, чтобы при дублях
# перечитать проблемное фото без повторной съёмки.
LAST_PHOTOS = {}
LAST_PHOTO_TTL = 1800
# Прогресс распознавания по job-id: клиент опрашивает /api/recognize/progress.
RECOG_JOBS = {}
RECOG_JOB_TTL = 900
MAX_BODY = 16 * 1024 * 1024
STATE_DIR = os.environ.get('OFC_STATE_DIR') or os.path.expanduser('~/.hermes/state')
LOG_PATH = os.path.join(STATE_DIR, 'ofc-recognize.log')
ASK_SEM = threading.Semaphore(4)   # одновременно к RouterAI — не больше 4 запросов
ASK_ATTEMPTS = 3                   # повторы при сетевой ошибке/429/5xx


def _job_set(jid, **kw):
    """Состояние задачи распознавания (для опроса прогресса клиентом)."""
    if not jid:
        return
    if 'try_' in kw:
        kw['try'] = kw.pop('try_')
    now = time.time()
    j = RECOG_JOBS.setdefault(jid, {'started': now})
    j.update(kw)
    j['updated'] = now
    if len(RECOG_JOBS) > 50:
        cut = now - RECOG_JOB_TTL
        for k in [k for k, v in RECOG_JOBS.items() if v.get('updated', 0) < cut]:
            RECOG_JOBS.pop(k, None)


def recognize_again_post(slot=None, taken=None, progress=None, dev_id=None):
    """Перечитать сохранённое фото (по месту или последнее фото устройства) с эскалацией —
    когда нашлись дубли. Возвращает (код, ответ) в формате /api/recognize плюс 'slot'."""
    now = time.time()
    for k in list(LAST_PHOTOS):
        if now - LAST_PHOTOS[k].get('ts', 0) > LAST_PHOTO_TTL:
            LAST_PHOTOS.pop(k, None)
    rec = None
    if isinstance(slot, int) and not isinstance(slot, bool):
        rec = LAST_PHOTOS.get('p:%d' % slot)
    elif dev_id:
        rec = LAST_PHOTOS.get('d:%s' % dev_id)
    if not rec:
        return 409, {'ok': False, 'error': 'фото не сохранилось — снимите стол заново',
                     'slot': slot}
    res = recognize(rec['raw'], taken=taken if taken is not None else rec.get('taken'),
                    progress=progress, alt_jpeg=rec.get('alt'))
    res['slot'] = rec.get('slot')
    res['by_dev'] = bool(dev_id and not isinstance(slot, int))
    return 200, res


def _recognize_job_run(job, raw, taken, alt, dev, t0, ip):
    """Распознавание в фоне для POST /api/recognize.

    KeenDNS-прокси на роутере обрывает долгий POST (распознавание с эскалацией —
    до 300 с) и отдаёт HTML-страницу ошибки: клиент падал на разборе JSON
    («Unexpected token '<'»). Поэтому POST сразу отвечает {ok, pending, job}, а ход и
    результат ложатся в RECOG_JOBS[job] — клиент забирает их через /api/recognize/progress."""
    def prog(d):
        _job_set(job, try_=d.get('try'), max_=d.get('max'), stage=d.get('stage'),
                 problems=d.get('problems'), seconds=d.get('seconds'), done=False,
                 model=d.get('model'), step_seconds=d.get('step_seconds'),
                 step_est=d.get('step_est'), steps=d.get('steps'), verify=d.get('verify'))
    try:
        res = recognize(raw, taken=taken, progress=prog, alt_jpeg=alt)
    except Exception as e:
        log_event({'event': 'error', 'ip': ip, 'bytes': len(raw),
                   'error': '%s: %s' % (type(e).__name__, e), 'wall': round(time.time() - t0, 1)})
        _save_problem_photo(raw, None, 'error', alt)
        _job_set(job, done=True, error='%s: %s' % (type(e).__name__, e),
                 seconds=round(time.time() - t0, 1))
        return
    # Запоминаем фото: по месту (кто снимал) и по устройству — при дублях перечитаем
    # его без новой съёмки.
    slot = dev.get('player')
    if res.get('ok'):
        item = {'raw': raw, 'alt': alt, 'taken': list(taken or []), 'ts': time.time(),
                'slot': slot if isinstance(slot, int) and not isinstance(slot, bool) else None}
        if item['slot'] is not None:
            LAST_PHOTOS['p:%d' % item['slot']] = item
        if dev.get('id'):
            LAST_PHOTOS['d:%s' % dev['id']] = item
        # последнее фото расклада — в кольцо для разбора спорных ситуаций
        save_deal_photo(raw, item['slot'], res)
    _save_problem_photo(raw, res, 'recognize', alt)
    log_event({'event': 'recognize', 'ip': ip, 'bytes': len(raw),
               'path': res.get('path'), 'tries': res.get('tries'), 'escalated': res.get('escalated'),
               'players': len(res.get('players') or []),
               'positions': [p.get('position') for p in (res.get('players') or [])],
               'taken': len(taken or []),
               'warnings': res.get('warnings') or [],
               'seconds': res.get('seconds'), 'cost': res.get('cost'),
               'wall': round(time.time() - t0, 1), **_recog_trace(res)})
    _job_set(job, done=True, seconds=res.get('seconds'), path=res.get('path'),
             tries=res.get('tries'), stage='готово', problems=0, result=res)


def _recognize_again_job_run(job, slot, taken2, dev, who):
    """Фоновая версия POST /api/recognize/again (см. _recognize_job_run)."""
    def prog(d):
        _job_set(job, try_=d.get('try'), max_=d.get('max'), stage=d.get('stage'),
                 problems=d.get('problems'), seconds=d.get('seconds'), done=False,
                 model=d.get('model'), step_seconds=d.get('step_seconds'),
                 step_est=d.get('step_est'), steps=d.get('steps'), verify=d.get('verify'))
    try:
        code, res = recognize_again_post(slot, taken2, progress=prog, dev_id=dev.get('id'))
    except Exception as e:
        log_event({'event': 'again_error', 'slot': slot,
                   'error': '%s: %s' % (type(e).__name__, e)})
        _job_set(job, done=True, error='%s: %s' % (type(e).__name__, e))
        return
    try:
        rec = (LAST_PHOTOS.get('p:%d' % slot) if isinstance(slot, int) and not isinstance(slot, bool)
               else LAST_PHOTOS.get('d:%s' % dev.get('id'))) or {}
        if rec.get('raw') and code == 200:
            _save_problem_photo(rec['raw'], res, 'again', rec.get('alt'))
    except Exception:
        pass
    log_event({'event': 'recognize_again', 'slot': slot, 'by': who, 'code': code,
               'path': res.get('path'), 'tries': res.get('tries'),
               'warnings': res.get('warnings') or [], 'seconds': res.get('seconds'),
               'cost': res.get('cost'), **_recog_trace(res)})
    if code == 200:
        _job_set(job, done=True, seconds=res.get('seconds'), path=res.get('path'),
                 tries=res.get('tries'), stage='готово', problems=0, result=res)
    else:
        _job_set(job, done=True, error=res.get('error') or ('код %s' % code))


# ── Проблемные распознавания (фото для разбора) ────────────────────────────────
# Владелец (30.12.2026): «в игре, когда будет ошибка (пользователь переснимает или правит
# вручную) — зафиксируй фото, проведи исследование и дай рекомендацию». Сервер сохраняет
# фото распознавания с предупреждениями/эскалацией/ошибкой в PROBLEM_DIR (+ .json с
# метаданными); чистое распознавание не сохраняется. Разбор — scripts/exp_report.py.
PROBLEM_DIR = os.environ.get('OFC_PROBLEM_DIR') or os.path.join(STATE_DIR, 'ofc-problems')
PROBLEM_MAX = 200


def _save_problem_photo(raw, res=None, kind='recognize', alt=None):
    """Сохранить фото проблемного распознавания (вернёт имя файла или None)."""
    try:
        w = (res or {}).get('warnings') or []
        tries = (res or {}).get('tries') or 0
        if res is not None and not w and tries <= 1 and res.get('ok'):
            return None
        os.makedirs(PROBLEM_DIR, exist_ok=True)
        base = time.strftime('%Y%m%d-%H%M%S') + '-' + kind
        with open(os.path.join(PROBLEM_DIR, base + '.jpg'), 'wb') as f:
            f.write(raw)
        meta = {'ts': time.strftime('%Y-%m-%d %H:%M:%S'), 'kind': kind, 'file': base + '.jpg',
                'warnings': w, 'tries': tries, 'path': (res or {}).get('path'),
                'seconds': (res or {}).get('seconds'), 'cost': (res or {}).get('cost'),
                'model': (res or {}).get('model'), 'attempts': (res or {}).get('attempts'),
                'consensus': (res or {}).get('consensus')}
        if alt:
            with open(os.path.join(PROBLEM_DIR, base + '-alt.jpg'), 'wb') as f:
                f.write(alt)
            meta['alt'] = base + '-alt.jpg'
        with open(os.path.join(PROBLEM_DIR, base + '.json'), 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        files = sorted(x for x in os.listdir(PROBLEM_DIR) if x.endswith('.jpg') and not x.endswith('-alt.jpg'))
        for x in files[:-PROBLEM_MAX]:
            for nm in (x[:-4] + '.jpg', x[:-4] + '.json', x[:-4] + '-alt.jpg'):
                try:
                    os.remove(os.path.join(PROBLEM_DIR, nm))
                except Exception:
                    pass
        log_event({'event': 'problem_saved', 'file': base + '.jpg', 'tries': tries, 'warnings': w[:4]})
        return base + '.jpg'
    except Exception as e:
        log_event({'event': 'problem_save_error', 'error': '%s: %s' % (type(e).__name__, e)})
        return None


# ── Последние фото раскладов (для разбора спорных ситуаций) ─────────────────────
# Владелец (01.01.2027): «сохраняй последние фото раскладов, для спорных ситуаций».
# Каждое распознанное фото кладётся в PIC_DIR кольцом (PIC_MAX последних, старше
# PIC_TTL удаляются); index.json — время, место, распознанные карты, предупреждения.
# Клиент показывает фото из списка раздач («Серия») и из окна результата раунда.
PIC_DIR = os.environ.get('OFC_PHOTO_DIR') or os.path.join(STATE_DIR, 'ofc-last-photos')
PIC_MAX = 80
PIC_TTL = 14 * 86400
PIC_LOCK = threading.Lock()


def _pic_index():
    try:
        with open(os.path.join(PIC_DIR, 'index.json'), encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _pic_write_index(items):
    p = os.path.join(PIC_DIR, 'index.json')
    tmp = p + '.new'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(items, f, ensure_ascii=False)
    os.replace(tmp, p)


def _pic_cards(res):
    try:
        return [c for p in (res.get('players') or [])
                for line in ('top', 'mid', 'bot') for c in (p.get(line) or [])]
    except Exception:
        return []


def save_deal_photo(raw, slot, res=None):
    """Сохранить фото расклада в кольцо PIC_DIR. Возвращает имя файла или None."""
    if not raw:
        return None
    try:
        with PIC_LOCK:
            os.makedirs(PIC_DIR, exist_ok=True)
            ts = time.time()
            s = slot if isinstance(slot, int) and not isinstance(slot, bool) else None
            base = time.strftime('%Y%m%d-%H%M%S', time.localtime(ts)) + '-%03d' % int((ts % 1) * 1000)
            name = base + ('-s%d' % s if s is not None else '-sx') + '.jpg'
            k = 2
            while os.path.exists(os.path.join(PIC_DIR, name)):   # имя уникально (бывает в одну мс)
                name = base + ('-s%d' % s if s is not None else '-sx') + '-%d.jpg' % k
                k += 1
            with open(os.path.join(PIC_DIR, name), 'wb') as f:
                f.write(raw)
            items = _pic_index()
            items.append({'file': name, 'ts': round(ts, 3), 'slot': s,
                          'cards': _pic_cards(res or {}),
                          'warnings': list((res or {}).get('warnings') or [])[:4],
                          'seconds': (res or {}).get('seconds')})
            keep, drop = [], []
            for it in items:
                (drop if ts - it.get('ts', 0) > PIC_TTL else keep).append(it)
            if len(keep) > PIC_MAX:
                drop += keep[:-PIC_MAX]
                keep = keep[-PIC_MAX:]
            for it in drop:
                try:
                    os.remove(os.path.join(PIC_DIR, os.path.basename(it.get('file') or '')))
                except OSError:
                    pass
            _pic_write_index(keep)
            return name
    except Exception as e:
        try:
            log_event({'event': 'photo_save_error', 'error': '%s: %s' % (type(e).__name__, e)})
        except Exception:
            pass
        return None


def find_deal_photos(frm=None, to=None):
    """Фото раскладов в окне [frm, to] по местам: [{slot, ts, file}] — последнее на слот."""
    out = {}
    with PIC_LOCK:
        items = _pic_index()
    for it in items:
        s = it.get('slot')
        if s is None:
            continue
        t = it.get('ts', 0)
        if frm is not None and t < frm:
            continue
        if to is not None and t > to:
            continue
        if s not in out or t > out[s]['ts']:
            out[s] = {'slot': s, 'ts': t, 'file': it.get('file')}
    return [out[k] for k in sorted(out)]


def deal_photo_bytes(fname):
    """Байты сохранённого фото по имени из index.json (иначе None)."""
    fname = os.path.basename(fname or '')
    if not fname or not fname.endswith('.jpg'):
        return None
    with PIC_LOCK:
        if not any(it.get('file') == fname for it in _pic_index()):
            return None
    p = os.path.join(PIC_DIR, fname)
    try:
        with open(p, 'rb') as f:
            return f.read()
    except OSError:
        return None


# ── Стенд экспериментов (/exp.html, /api/exp) ─────────────────────────────────────
# Присланное фото прогоняется по всем моделям и ступеням с замером времени и цены:
# для подбора состава лестницы и лимита ожидания. Фото и итог сохраняются в EXP_DIR.
EXP_DIR = os.environ.get('OFC_EXP_DIR') or os.path.expanduser('~/.hermes/cache/scratch/ofc-exp')
EXP_JOBS = {}
EXP_JOB_TTL = 1800


def _exp_set(jid, **kw):
    if not jid:
        return
    now = time.time()
    j = EXP_JOBS.setdefault(jid, {'started': now})
    j.update(kw)
    j['updated'] = now
    if len(EXP_JOBS) > 30:
        cut = now - EXP_JOB_TTL
        for k in [k for k, v in EXP_JOBS.items() if v.get('updated', 0) < cut]:
            EXP_JOBS.pop(k, None)


def _exp_cards(res):
    out = []
    for p in (res or []):
        out += list(p.get('top') or []) + list(p.get('mid') or []) + list(p.get('bot') or [])
    return out


def _exp_as_result(pls):
    out = []
    for p in (pls or []):
        if p.get('lines'):
            out.append({'position': p.get('position'), 'top': p['lines']['top'],
                        'mid': p['lines']['mid'], 'bot': p['lines']['bot']})
    return out


def _exp_whole(im, model):
    pls, c = _whole_players(im, model=model, timeout=60)
    return _exp_as_result(pls), c, 0


def _exp_consensus(im, models=None):
    res, c, w, fx, info = _consensus_round(im, budget=120, models=models)
    return res, c, int(info.get('unsure_count') or 0)


def _exp_crops(im):
    res, c, w = _recognize_crops(im, deadline=None)
    return res, c, 0


def _exp_recognize(raw):
    r = recognize(raw)
    return r.get('players') or [], r.get('cost') or 0.0, 0


def _exp_timed(fn):
    t = time.time()
    try:
        res, cost, extra = fn()
        return {'sec': round(time.time() - t, 1), 'cost': round(cost or 0.0, 3),
                'score': _problem_score(res, 2 if len(res or []) > 4 else 1, None, extra or 0),
                'players': len(res or []), 'cards': _exp_cards(res)}
    except Exception as e:
        return {'sec': round(time.time() - t, 1), 'error': '%s: %s' % (type(e).__name__, str(e)[:200])}


def _exp_job_run(job, raw):
    """Фон: все модели и ступени на одном фото. Ход — в EXP_JOBS[job] (done_n/total/step)."""
    t_all = time.time()
    try:
        os.makedirs(EXP_DIR, exist_ok=True)
        fname = time.strftime('%Y%m%d-%H%M%S') + '-' + job + '.jpg'
        fpath = os.path.join(EXP_DIR, fname)
        with open(fpath, 'wb') as f:
            f.write(raw)
        im = Image.open(io.BytesIO(raw)).convert('RGB')
        try:
            from PIL import ImageOps
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        tests = [
            ('whole ' + MODEL_TITLES[MODEL], lambda: _exp_whole(im, MODEL)),
            ('whole ' + MODEL_TITLES[MODEL_ALT], lambda: _exp_whole(im, MODEL_ALT)),
            ('whole ' + MODEL_TITLES[MODEL_VERIFY], lambda: _exp_whole(im, MODEL_VERIFY)),
            ('whole ' + MODEL_TITLES[MODEL_QWEN], lambda: _exp_whole(im, MODEL_QWEN)),
            ('whole ' + MODEL_TITLES[MODEL_PRO], lambda: _exp_whole(im, MODEL_PRO)),
            ('консилиум 3 модели', lambda: _exp_consensus(im)),
            ('консилиум 2 (Flash + Haiku)', lambda: _exp_consensus(im, (MODEL, MODEL_ALT))),
            ('кропы Gemini 3.1 Pro', lambda: _exp_crops(im)),
            ('recognize как в приложении (лимит %d с)' % ESC_DEADLINE, lambda: _exp_recognize(raw)),
        ]
        results = []
        _exp_set(job, total=len(tests), done_n=0, step='', results=results, done=False)
        for k, (name, fn) in enumerate(tests):
            _exp_set(job, step=name, done_n=k)
            r = _exp_timed(fn)
            r['name'] = name
            results.append(r)
            _exp_set(job, results=results)
        _exp_set(job, done=True, step='готово', done_n=len(tests), results=results,
                 file=fname, wall=round(time.time() - t_all, 1))
        log_event({'event': 'exp', 'file': fname, 'wall': round(time.time() - t_all, 1),
                   'rows': [{k: r.get(k) for k in ('name', 'sec', 'cost', 'score', 'error', 'cards')}
                            for r in results]})
    except Exception as e:
        _exp_set(job, done=True, error='%s: %s' % (type(e).__name__, e))
        log_event({'event': 'exp_error', 'error': '%s: %s' % (type(e).__name__, e)})


def _recog_trace(res):
    """Поля следа лестницы для журнала: первая модель, модель-победитель, перебранные ступени."""
    return {'first_model': res.get('first_model'), 'model': res.get('model'),
            'models': res.get('models'), 'verify_model': res.get('verify_model'),
            'consensus': res.get('consensus'), 'attempts': res.get('attempts')}


def log_event(rec):
    """Журнал распознаваний (JSONL): время, расклады, предупреждения, длительность, стоимость."""
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        rec = dict(rec, ts=time.strftime('%Y-%m-%d %H:%M:%S'))
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


def _recogs():
    """Все записи журнала о распознаваниях (без служебных событий)."""
    rows = []
    try:
        with open(LOG_PATH, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get('event') in ('recognize', 'recognize_again'):
                    rows.append(r)
    except Exception:
        pass
    return rows


def _recog_agg(rows):
    """Сводка по пачке записей: сколько, чисто с первой, эскалаций, с замечаниями, время, цена."""
    n = len(rows)
    if not n:
        return None
    clean1 = sum(1 for r in rows if (r.get('tries') or 1) == 1 and not r.get('warnings'))
    esc = sum(1 for r in rows if (r.get('tries') or 1) > 1)
    war = sum(1 for r in rows if r.get('warnings'))
    cost = sum(float(r.get('cost') or 0) for r in rows)
    sec = sum(float(r.get('seconds') or 0) for r in rows)
    return {'n': n, 'clean1': clean1, 'clean1_pct': round(100.0 * clean1 / n, 1),
            'escalated': esc, 'warned': war, 'warned_pct': round(100.0 * war / n, 1),
            'cost': round(cost, 2), 'avg_cost': round(cost / n, 2),
            'avg_seconds': round(sec / n, 1)}


def recognize_stats(days=30):
    """Сводка по журналу распознаваний: за сегодня / 7 дней / всё и по моделям.

    Модели пишутся с ofc-v105 (first_model — кто читал первым, model — кто дал ответ,
    attempts — перебранные ступени); у старых записей их нет — они идут в «не записано».
    """
    rows = _recogs()
    now = time.time()
    today = time.strftime('%Y-%m-%d 00:00:00', time.localtime(now))
    week = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now - 7 * 86400))
    by_first, by_win = {}, {}
    for r in rows:
        by_first.setdefault(r.get('first_model') or 'не записано', []).append(r)
        if r.get('model'):
            by_win.setdefault(r['model'], []).append(r)

    def ladder(has_alt):
        return [{'no': i + 1, 'label': s['label'], 'model': s['model'], 'est': s['est']}
                for i, s in enumerate(_ladder_steps(_escalation_ladder(has_alt)))]

    return {'ok': True,
            'first_model_now': MODEL_TITLES.get(MODEL, MODEL),
            'verify_now': MODEL_TITLES.get(MODEL_VERIFY, MODEL_VERIFY),
            'consensus_models': [MODEL_TITLES.get(m, m) for m in CONSENSUS_MODELS],
            'ladder_alt': ladder(True), 'ladder_single': ladder(False),
            'all': _recog_agg(rows),
            'week': _recog_agg([r for r in rows if (r.get('ts') or '') >= week]),
            'today': _recog_agg([r for r in rows if (r.get('ts') or '') >= today]),
            'by_first_model': {k: _recog_agg(v) for k, v in
                               sorted(by_first.items(), key=lambda kv: -len(kv[1]))},
            'by_win_model': {k: _recog_agg(v) for k, v in
                             sorted(by_win.items(), key=lambda kv: -len(kv[1]))},
            'log_rows': len(rows)}


NAMES_PATH = os.path.join(STATE_DIR, 'ofc-names.json')
STATE_PATH = os.path.join(STATE_DIR, 'ofc-state.json')
DEVICES_PATH = os.path.join(STATE_DIR, 'ofc-devices.json')
STATE_LOCK = threading.Lock()
NAMES_LOCK = threading.Lock()
DEV_LOCK = threading.Lock()
COOKIE_NAME = 'ofc_sess'
INVITE_TTL = 30 * 60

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

P_ONE = """На фрагменте фото — одна игральная карта из колоды (расклад китайского покера, карта может быть чуть повёрнута).
Назови её ранг и масть. Обозначения: ранг 2..9,T,J,Q,K,A; масть s=пики, h=червы, d=бубны, c=трефы.
Масть определяй по форме значка: пики — остроконечная фигура с ножкой, трефы — трилистник, червы — сердце, бубны — ромб.
Пики и трефы обе чёрные — их различай только по форме: у пики верх ОСТРЫЙ (один треугольный кончик, ниже два острых крыла), у трефы сверху КРУГЛЫЙ лепесток и два круглых по бокам (форма клевера). Пика — одна вытянутая острая фигура, трефа — три круглые доли.
Ответь ТОЛЬКО JSON: {"c":"Ah"}."""


def api_key():
    """Ключ RouterAI: сначала ROUTERAI_API_KEY в окружении, потом файл ENV_PATH."""
    v = (os.environ.get('ROUTERAI_API_KEY') or '').strip()
    if v:
        return v
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding='utf-8') as f:
            for line in f:
                if line.startswith(KEY_NAME + '='):
                    v = line.split('=', 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
    raise RuntimeError('нет ключа RouterAI: задайте ROUTERAI_API_KEY в окружении или '
                       + KEY_NAME + ' в ' + ENV_PATH)


def farm_key():
    """Ключ локальной модели фермы: FARM_API_KEY в окружении, потом FARM_KEY_NAME в ENV_PATH.
    Пусто — локальный голос выключен (это не ошибка распознавания)."""
    v = (os.environ.get('FARM_API_KEY') or '').strip()
    if v:
        return v
    if os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, encoding='utf-8') as f:
                for line in f:
                    if line.startswith(FARM_KEY_NAME + '='):
                        v = line.split('=', 1)[1].strip().strip('"').strip("'")
                        if v:
                            return v
        except Exception:
            return ''
    return ''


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


def _lines_order(cards):
    """Индексы 13 карт в порядке трёх линий (3/5/5); внутри линии — слева направо.
    Направление линий ищется перебором угла: берём то, при котором точки лучше всего
    делятся на три плотные полосы."""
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
                best = (ss, o, nx, ny)
    _ss, o, nx, ny = best
    tx, ty = -ny, nx            # ось вдоль линии; разворачиваем слева направо
    if tx < 0 or (tx == 0 and ty < 0):
        tx, ty = -tx, -ty
    out = []
    for a, b in ((0, 3), (3, 8), (8, 13)):
        out += sorted(o[a:b], key=lambda i: pts[i][0] * tx + pts[i][1] * ty)
    return out


def cards_to_lines(cards):
    """13 карт с координатами -> линии 3/5/5: ищем направление, по которому точки делятся на полосы."""
    o = _lines_order(cards)
    g3, g5a, g5b = o[:3], o[3:8], o[8:]
    return {
        'top': [cards[i][0] for i in g3],
        'mid': [cards[i][0] for i in g5a],
        'bot': [cards[i][0] for i in g5b],
    }


def _cards_canon(cards):
    """13 карт в каноническом порядке (верх/середина/низ, слева направо) — чтобы
    сверять два чтения позиционно, даже если модель перечислила карты иначе."""
    return [cards[i] for i in _lines_order(cards)]


def ask(content_blocks, max_tokens=4000, timeout=240, temperature=0, model=None):
    mname = model or MODEL
    body = {'model': mname, 'max_tokens': max_tokens, 'temperature': temperature,
            'messages': [{'role': 'user', 'content': content_blocks}]}
    if mname in REASONING_OFF:            # мышление модели выключено (см. REASONING_OFF)
        body['reasoning'] = REASONING_OFF[mname]
    payload = json.dumps(body).encode()

    def _post():
        with ASK_SEM:                          # не больше 4 запросов к RouterAI разом
            req = urllib.request.Request(BASE + '/chat/completions', data=payload,
                                         headers={'Authorization': 'Bearer ' + api_key(),
                                                  'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)

    d = None
    last = None
    for attempt in range(1, ASK_ATTEMPTS + 1):
        try:
            # timeout — лимит на ВЕСЬ ответ, а не только на отдельное чтение сокета:
            # urlopen(timeout=) у RouterAI не срабатывал (тело отдаётся частями —
            # при timeout=30 запрос шёл 47 с). Запрос идёт в рабочем потоке, ждём
            # результат не дольше timeout; не дождались — TimeoutError (без ретрая).
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ask')
            fut = pool.submit(_post)
            try:
                d = fut.result(timeout=timeout)
            except FutureTimeout:
                pool.shutdown(wait=False)      # поток доработает и умрёт по таймауту сокета
                raise TimeoutError('ответ модели не получен за %.0f с' % timeout)
            pool.shutdown(wait=False)
            break
        except Exception as e:
            last = e
            log_event({'event': 'ask_error', 'attempt': attempt,
                       'error': '%s: %s' % (type(e).__name__, e)})
            # Таймаут не повторяем: ждать столько же ещё раз — только терять время
            if isinstance(e, (TimeoutError, socket.timeout)):
                break
            if attempt < ASK_ATTEMPTS:
                time.sleep(2.0 * attempt)
    if d is None:
        raise last
    ch = d['choices'][0]
    msg = ch['message']
    txt = msg.get('content') or msg.get('reasoning_content') or ''
    cost = (d.get('usage') or {}).get('cost') or 0
    if not txt.strip():
        # Пустой content: обычно max_tokens съели рассуждения модели (finish_reason=length)
        # или сработал отказ. Пишем суть в текст ошибки, чтобы это было видно в логе.
        u = d.get('usage') or {}
        raise ValueError('пустой ответ модели (finish_reason=%s, completion=%s%s)' % (
            ch.get('finish_reason'), u.get('completion_tokens'),
            ', отказ' if msg.get('refusal') else ''))
    return txt, cost


class JSONError(ValueError):
    """Ошибка разбора ответа модели; raw — начало ответа (для лога, не для UI)."""
    def __init__(self, msg, raw=''):
        super().__init__(msg)
        self.raw = raw or ''


def parse_json(txt):
    """Разбор JSON из ответа модели. Терпимый: flash-lite/3.6 иногда роняют кавычку
    в ключе ("x":314,y":236) или оборачивают в ```json — тогда достаём карты регуляркой."""
    m = re.search(r'\{.*\}', txt, re.S)
    if not m:
        raise JSONError('в ответе модели нет JSON', txt)
    s = re.sub(r'```(?:json)?', '', m.group(0)).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    cards = re.findall(r'"c"\s*:\s*"([^"]{2,3})"\s*,\s*"?x"?\s*:\s*(\d+(?:\.\d+)?)\s*,\s*"?y"?\s*:\s*(\d+(?:\.\d+)?)', txt)
    if not cards:
        raise JSONError('в ответе модели битый JSON', txt)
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


def parse_taken(s):
    """Список карт 'Kd,Ah,...' (уже выложены у других игроков) -> ['Kd', 'Ah'].
    Повторы сохраняются: при двойной колоде карта может быть занята дважды."""
    out = []
    for part in re.split(r'[,\s;]+', (s or '').strip()):
        if not part:
            continue
        c = norm_card(part)
        if c != '??':
            out.append(c)
    return out


def taken_hint(taken):
    """Строка-подсказка для модели: этих карт в раскладе быть не может."""
    if not taken:
        return ''
    return ('\nВ раскладе, который снимают, этих карт быть не может — они уже выложены '
            'у других игроков (одна колода, 52 карты): ' + ', '.join(sorted(set(taken))))


def _issues(pls, deck_limit, taken=None):
    """Индексы раскладов с '??' или с дублем карты сверх лимита колод.
    taken — карты, уже занятые другими игроками (повтор = ошибка чтения)."""
    copies, bad = {}, set()
    for i, pl in enumerate(pls):
        for c in pl['top'] + pl['mid'] + pl['bot']:
            if c == '??':
                bad.add(i)
                continue
            copies.setdefault(c, []).append(i)
    for c in (taken or []):
        if c in copies:
            copies[c].append(-1)
    for owners in copies.values():
        if len(owners) > deck_limit:
            bad.update(i for i in owners if i >= 0)
    return bad


def _problem_score(pls, deck_limit, taken=None, unsure=0):
    """Число бед в результате: '??' + дубли сверх лимита колод (с учётом taken)
    + unsure — карты, масть которых не подтвердили голоса/цвет/переспрос.
    0 — положительный результат (эскалацию можно останавливать)."""
    n = 0 if not unsure else int(unsure)
    if not pls:
        return 1000              # ни одного расклада — не положительный результат
    for pl in pls:
        cards = pl['top'] + pl['mid'] + pl['bot']
        if len(cards) != 13:
            n += 13            # неполный расклад — не положительный результат
        n += sum(1 for c in cards if c == '??')
    copies = {}
    for i, pl in enumerate(pls):
        for c in pl['top'] + pl['mid'] + pl['bot']:
            if c != '??':
                copies.setdefault(c, []).append(i)
    for c in (taken or []):
        if c in copies:
            copies[c].append(-1)
    for owners in copies.values():
        if len(owners) > deck_limit:
            n += len(owners) - deck_limit
    return n


def _unsure_from_warnings(ws):
    """Сколько карт в предупреждениях «масть не подтверждена: A/B, C/D»."""
    n = 0
    for w in (ws or ()):
        k = w.find('масть не подтверждена:')
        if k < 0:
            continue
        tail = w[k + len('масть не подтверждена:'):].strip()
        n += len([x for x in tail.split(',') if x.strip()])
    return n


def _parse_whole(txt):
    """Разбор ответа P_WHOLE в список раскладов ({position, lines, cards, bbox}).
    Общий для облачного чтения и локального голоса фермы."""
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
        out.append({'position': pos, 'lines': lines, 'cards': cards, 'bbox': _bbox_pct(p.get('bbox') or [])})
    return out


def _whole_players(im, temperature=0, taken=None, model=None, timeout=240):
    """Один запрос: все расклады и все карты с координатами (P_WHOLE)."""
    txt, c = ask([{'type': 'text', 'text': P_WHOLE + taken_hint(taken)}, img_block(im, 1200)],
                 max_tokens=8000, temperature=temperature, model=model, timeout=timeout)
    return _parse_whole(txt), c


def _farm_players(im, taken=None, timeout=None):
    """Локальное чтение фото фермой (Gemma 4 26B-A4B с mmproj) — бесплатный третий голос.
    Возвращает (pls в формате _whole_players, секунды). Бросает при недоступности/ошибке —
    вызывающий просто пропускает голос (распознавание не ломается)."""
    k = farm_key()
    if not k:
        raise RuntimeError('нет ключа фермы (%s)' % FARM_KEY_NAME)
    body = {'model': FARM_MODEL, 'max_tokens': 8000, 'temperature': 0,
            'chat_template_kwargs': {'enable_thinking': False},   # gemma 4 иначе думает в reasoning
            'messages': [{'role': 'user', 'content': [
                {'type': 'text', 'text': P_WHOLE + taken_hint(taken)},
                img_block(im, 1200)]}]}
    req = urllib.request.Request(FARM_BASE + '/chat/completions', data=json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + k,
                                          'Content-Type': 'application/json'})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout or FARM_TIMEOUT) as r:
        d = json.load(r)
    ch = d['choices'][0]
    txt = ch['message'].get('content') or ''
    if not txt.strip():
        raise ValueError('пустой ответ фермы (finish_reason=%s)' % ch.get('finish_reason'))
    return _parse_whole(txt), round(time.time() - t0, 1)


def _farm_canon_for(p, farm):
    """Канон карт расклада p по данным фермы (выбор по IoU bbox, как в _verify_read).
    None — ферма не дала полного (13 карт) расклада для этой позиции."""
    if not farm:
        return None
    best = None
    for q in farm:
        if not q.get('lines') or len(q.get('cards') or []) != 13:
            continue
        iou = _bbox_iou(q.get('bbox') or [], p.get('bbox') or [])
        if best is None or iou > best[0]:
            best = (iou, q)
    if best is None:
        return None
    try:
        return [c0 for c0, _x, _y in _cards_canon(best[1]['cards'])]
    except Exception:
        return None


# ─────────── верификация мастей: второе чтение всего фото + цвет пикселей ───────────

def _step_px(cards, W):
    """Медианный шаг между соседними картами расклада в пикселях фото
    (по координатам центров в тысячных). None, если карт меньше двух."""
    steps = []
    for i, (_, x1, y1) in enumerate(cards):
        d = [math.hypot(x1 - x2, y1 - y2) for j, (_, x2, y2) in enumerate(cards) if j != i]
        if d:
            steps.append(min(d))
    if not steps:
        return None
    steps.sort()
    return steps[len(steps) // 2] / 1000.0 * W


def _red_frac(im, x, y, rad):
    """Доля «красных» пикселей в квадрате вокруг центра карты (x,y — тысячные долей)."""
    W, H = im.size
    cx, cy = x / 1000.0 * W, y / 1000.0 * H
    box = (max(0, int(cx - rad)), max(0, int(cy - rad)), min(W, int(cx + rad)), min(H, int(cy + rad)))
    if box[2] - box[0] < 4 or box[3] - box[1] < 4:
        return None
    px = im.crop(box).getdata()
    n = red = 0
    for r, g, b in px:
        n += 1
        if r > 90 and r - g > 45 and r - b > 45:
            red += 1
    return red / n if n else None


def _card_is_red(im, x, y, step):
    """Цвет масти карты по пикселям: True — красная (h/d), False — чёрная (s/c), None — не понять."""
    fr = _red_frac(im, x, y, max(6.0, step * 0.34))
    if fr is None:
        return None
    if fr > 0.02:
        return True
    if fr < 0.002:
        return False
    return None   # между порогами — не уверены


def _bbox_iou(a, b):
    """Пересечение двух bbox ([x0,y0,x1,y1] в одних единицах) — доля от большей площади."""
    if len(a) != 4 or len(b) != 4:
        return 0.0
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    sa = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    sb = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    big = max(sa, sb)
    return inter / big if big > 0 else 0.0


def _verify_read(im, p, timeout=240):
    """Второе чтение мастей: всё фото целиком (P_WHOLE), но другой моделью (MODEL_VERIFY).

    Раньше читали «сетку» увеличенных кропов одним запросом — оказалось хуже по всем
    статьям: на сетке модели путают масти и ячейки (haiku 0-3/13, flash-lite 9-11/13),
    а на целом фото все читают 13/13; плюс gemini-3.6-flash на сетке тратил ~1900
    токенов на скрытые рассуждения — 11-20 с и 0.7-0.9 ₽ за запрос, а иногда весь
    max_tokens уходил на них (finish_reason=length) и JSON не было («второе чтение
    мастей не удалось»).

    Возвращает ([card]*13 в каноническом порядке | None, cost)."""
    try:
        txt, c = ask([{'type': 'text', 'text': P_WHOLE}, img_block(im, 1200)],
                     max_tokens=4000, model=MODEL_VERIFY, timeout=timeout)
    except Exception as e:
        log_event({'event': 'verify_error', 'error': '%s: %s' % (type(e).__name__, e)})
        return None, 0.0
    try:
        obj = parse_json(txt)
    except Exception as e:
        log_event({'event': 'verify_nojson', 'error': str(e)[:200], 'text': (txt or '')[:300]})
        return None, c
    players = obj.get('players') if isinstance(obj, dict) else None
    if not isinstance(players, list) or not players:
        return None, c
    best = None
    for q in players:
        if not isinstance(q, dict):
            continue
        iou = _bbox_iou(_bbox_pct(q.get('bbox') or []), p.get('bbox') or [])
        if best is None or iou > best[0]:
            best = (iou, q)
    if best is None:
        return None, c
    cards = []
    for it in (best[1].get('cards') or []):
        if not isinstance(it, dict):
            continue
        try:
            x, y = float(it.get('x')), float(it.get('y'))
        except Exception:
            continue
        card = norm_card(it.get('c'))
        if card != '??':
            cards.append((card, x, y))
    if len(cards) != 13:
        return None, c
    try:
        return [c0 for c0, _x, _y in _cards_canon(cards)], c
    except Exception:
        return None, c


def _ask_one_card(im, card_xy, step, model=None, tile_px=360, pad=0.55, timeout=240):
    """Точечный переспрос по одной спорной карте (крупный кроп). Возвращает card | None.

    Чёрные масти (s/c) цвет пикселей не различает — для них решает только форма значка,
    и базовая модель на кропе может путать пики и трефы. Поэтому ответ по чёрной масти
    (и пустой ответ) уточняется сильной моделью (MODEL_PRO) на кропе крупнее.
    timeout — сколько ждать ответа (переспросы внутри ступени идут с бюджетом ступени)."""
    _, x, y = card_xy
    W, H = im.size
    cx, cy = x / 1000.0 * W, y / 1000.0 * H
    half = max(step * pad, 12.0)
    box = (max(0, int(cx - half)), max(0, int(cy - half)),
           min(W, int(cx + half)), min(H, int(cy + half)))
    if box[2] - box[0] < 4 or box[3] - box[1] < 4:
        return None

    def ask_one(m, px):
        try:
            tile = im.crop(box).resize((px, px))
            txt, _c = ask([{'type': 'text', 'text': P_ONE}, img_block(tile, 600)], max_tokens=300,
                          model=m, timeout=timeout)
            obj = parse_json(txt)
            one = norm_card(obj.get('c')) if isinstance(obj, dict) else '??'
        except Exception:
            return None
        return None if one == '??' else one

    used = model or MODEL_VERIFY
    one = ask_one(used, tile_px)
    if used != MODEL_PRO:
        if one is None:
            one = ask_one(MODEL_PRO, max(tile_px, 520))
        elif one[1] in 'sc':
            one = ask_one(MODEL_PRO, max(tile_px, 520)) or one
    # Чёрные масти (♠/♣): цвет не различает, а в углу фигурных значок мелкий — чаще всего
    # спорят J/Q/K. Второй кроп-переспрос сильной моделью на кропе крупнее: если ответ
    # расходится с первым и по рангу — карта остаётся спорной (None).
    if one and one[1] in 'sc':
        two = ask_one(MODEL_PRO, max(tile_px, 640))
        if two is None:
            return one
        return two if two[0] == one[0] else None
    return one


def _ask_with_deadline(im, card_xy, step, deadline=None):
    """Переспрос спорной карты с учётом бюджета ступени: время вышло — не переспрашиваем
    (карта просто останется в спорных). Без deadline — обычный переспрос."""
    if deadline is None:
        return _ask_one_card(im, card_xy, step)
    left = deadline - time.time()
    if left < 3:
        return None
    return _ask_one_card(im, card_xy, step, timeout=min(left, 30))


def _reconcile_multi(im, cards, readings, deadline=None, taken=None):
    """Сводит несколько чтений мастей (cards — базовое, readings — прочие голоса, каждый
    список 13 карт в каноническом порядке, как в cards).
    Голосование: вариант с двумя и более голосами принят сразу; если голоса разошлись
    (1:1 или все разные) — решает цвет пикселей карты, а если и он не различает —
    точечный переспрос. Если уверенный цвет ПРОТИВОРЕЧИТ принятому большинству —
    переспрос крупным кропом. taken — карты, уже выложенные у других игроков (одна
    колода): выбранный вариант, совпавший с ними, заменяется единственным свободным
    вариантом того же ранга из голосов (обычно ♠ ↔ ♣ у фигурных). Возвращает
    (новый cards, исправления, спорные)."""
    W = im.size[0]
    step = _step_px(cards, W) or 40.0
    out, fixes, unsure = [], [], []
    for j, (card, x, y) in enumerate(cards):
        votes = [card]
        for r in (readings or ()):
            if r and len(r) == len(cards):
                votes.append(r[j])
        cnt = {}
        for v in votes:
            cnt[v] = cnt.get(v, 0) + 1
        order = sorted(dict.fromkeys(votes), key=lambda v: (-cnt[v], votes.index(v)))
        pick = order[0]
        if cnt[pick] >= 2 and cnt[pick] < len(votes):
            # 2 голоса против 1 (спор при консилиуме): решает ещё и цвет пикселей
            red = _card_is_red(im, x, y, step)
            if red is not None and (pick[1] in 'hd') != red:
                third = _ask_with_deadline(im, (card, x, y), step, deadline)
                if third and (third[1] in 'hd') == red:
                    pick = third
                else:
                    # цвет пикселей уверенно против большинства, а переспрос не помог:
                    # если среди голосов ровно один вариант нужного цвета — берём его
                    # (оставлять заведомо противоречащую цвету масть незачем)
                    same = [v for v in order if (v[1] in 'hd') == red]
                    if len(same) == 1:
                        pick = same[0]
                    else:
                        unsure.append('/'.join(order))
        elif cnt[pick] >= 2:
            pass                       # единогласно — принято, переспрос не нужен
        else:
            # большинства нет — решает цвет, потом переспрос
            red = _card_is_red(im, x, y, step)
            if red is not None:
                same = [v for v in order if (v[1] in 'hd') == red]
                pick = same[0] if len(same) == 1 else None
            else:
                pick = None
            if pick is None:
                third = _ask_with_deadline(im, (card, x, y), step, deadline)
                if third and (red is None or (third[1] in 'hd') == red):
                    pick = third
                else:
                    pick = card            # не смогли решить — оставляем базовое чтение
                    unsure.append('/'.join(order))
        # Карта уже выложена у другого игрока (одна колода — 52): это признак ошибки
        # чтения. Если среди вариантов голосов есть та же карта другой масти и она
        # свободна — берём её: чаще всего спорят ♠ ↔ ♣ у фигурных (цвет не различает).
        if taken and pick and pick in taken:
            alts = [v for v in order if v != pick and len(v) == 2 and v[0] == pick[0]
                    and v not in taken]
            if len(alts) == 1:
                pick = alts[0]
                if unsure and unsure[-1] == '/'.join(order):
                    unsure.pop()           # вопрос решён — карта больше не спорная
        if pick != card:
            fixes.append({'from': card, 'to': pick})
        out.append((pick, x, y))
    return out, fixes, unsure


def _reconcile_cards(im, cards, grid_cards):
    """Сведение двух чтений (обёртка над _reconcile_multi для тестов и старого пути)."""
    return _reconcile_multi(im, cards, [grid_cards])


def _apply_fixes(im, pls, result, per, deck_limit, taken, deadline=None):
    """Применяет предложенные карты (per: {индекс: (canon, new_cards, unsure)}) к раскладам
    по одной карте: правка, создающая дубль (карта уже в руке или выложена другим игроком),
    решается кроп-переспросом спорной карты, а если переспрос подтверждает дубль —
    переспросом её пары. Возвращает (result, warnings, fixes)."""
    warnings, fixes_all = [], []
    for i in sorted(per):
        canon, new_cards, unsure = per[i]
        p = pls[i]
        cur = list(canon)
        step = _step_px(cur, im.size[0]) or 40.0
        done = set()                      # индексы карт, вопрос по которым уже решён

        def apply(idx, card):
            """Правка одной карты, если расклад остаётся без дублей и '??'."""
            nonlocal result
            trial = list(cur)
            trial[idx] = (card, cur[idx][1], cur[idx][2])
            try:
                lines = cards_to_lines(trial)
            except Exception:
                return False
            cand = [dict(r) for r in result]
            cand[i].update({'top': lines['top'], 'mid': lines['mid'], 'bot': lines['bot']})
            if _issues(cand, deck_limit, taken):
                return False
            fixes_all.append({'from': cur[idx][0], 'to': card, 'position': p['position']})
            cur[:] = trial
            result = cand
            done.add(idx)
            return True

        for j in range(len(cur)):
            if j in done or new_cards[j][0] == cur[j][0]:
                continue
            # 1. правка из свода голосов — если дубля нет, применяем сразу
            if apply(j, new_cards[j][0]):
                continue
            # 2. дубль: переспрос спорной карты крупным кропом
            third = _ask_with_deadline(im, cur[j], step, deadline)
            if third and third != cur[j][0] and apply(j, third):
                continue
            # 3. переспрос подтвердил нужную карту (дубль настоящий) → переспрос пары
            partner = None
            if third == new_cards[j][0]:
                partner = next((k for k in range(len(cur))
                                if k != j and cur[k][0] == new_cards[j][0]), None)
            if partner is not None:
                third2 = _ask_with_deadline(im, cur[partner], step, deadline)
                if third2 and third2 != cur[partner][0]:
                    trial = list(cur)
                    trial[j] = (new_cards[j][0], cur[j][1], cur[j][2])
                    trial[partner] = (third2, cur[partner][1], cur[partner][2])
                    try:
                        lines = cards_to_lines(trial)
                    except Exception:
                        lines = None
                    if lines:
                        cand = [dict(r) for r in result]
                        cand[i].update({'top': lines['top'], 'mid': lines['mid'], 'bot': lines['bot']})
                        if not _issues(cand, deck_limit, taken):
                            fixes_all.append({'from': cur[j][0], 'to': new_cards[j][0],
                                              'position': p['position']})
                            fixes_all.append({'from': cur[partner][0], 'to': third2,
                                              'position': p['position']})
                            cur[:] = trial
                            result = cand
                            done.update((j, partner))
                            continue
            unsure.append(cur[j][0] + '/' + new_cards[j][0])

        p['cards'] = cur
        if unsure:
            warnings.append('%s: масть не подтверждена: %s' % (p['position'], ', '.join(unsure)))
    return result, warnings, fixes_all


def _verify_suits(im, pls, result, deck_limit, taken, farm=None, deadline=None):
    """Второе чтение мастей (всё фото, другая модель) + сверка с первым чтением.
    Расхождения решает цвет пикселей карты, а если цвет не различает — точечный переспрос.
    Правки применяются по одной карте; если правка создаёт дубль (карта уже есть в руке
    или выложена другим игроком), спорную карту переспрашивают крупным кропом, а если
    переспрос подтверждает дубль — переспрашивают вторую карту из пары. Запросы по разным
    раскладам идут параллельно. Возвращает (result, cost, warnings, fixes).

    farm — данные локального голоса фермы (_farm_players): бесплатный третий голос рядом с
    облачным verify; при 2:1 (облако+verify+ферма) большинство решает без переспроса, а
    ошибки фермы s<->c как раз и снимаются большинством или кроп-переспросом."""
    def one(job):
        i, p = job
        cards = p.get('cards') or []
        cost, warns, fixes, unsure, new_cards = 0.0, [], [], [], None
        if len(cards) != 13:
            return i, None, None, cost, warns, fixes, unsure
        try:
            # Оба чтения — в каноническом порядке (верх/середина/низ, слева направо),
            # чтобы сравнивать позиционно.
            canon = _cards_canon(cards)
        except Exception:
            return i, None, None, cost, warns, fixes, unsure
        left = (deadline - time.time()) if deadline is not None else 240
        second, c = (None, 0.0) if left < 3 else _verify_read(im, p, timeout=max(3.0, left))
        cost += c
        if not second:
            warns.append('%s: второе чтение мастей не удалось' % p['position'])
        readings = [second] if second else []
        farm_cards = _farm_canon_for(p, farm)
        if farm_cards:
            readings.append(farm_cards)
        if not readings:
            return i, canon, None, cost, warns, fixes, unsure
        new_cards, fixes, unsure = _reconcile_multi(im, canon, readings, deadline=deadline, taken=taken)
        return i, canon, new_cards, cost, warns, fixes, unsure

    jobs = list(enumerate(pls))
    outs = []
    if len(jobs) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
            outs = list(ex.map(one, jobs))
    elif jobs:
        outs = [one(jobs[0])]

    cost = 0.0
    warnings = []
    per = {}
    for i, canon, new_cards, c, warns, fixes, unsure in outs:
        cost += c
        warnings += warns
        if new_cards is None:
            continue
        per[i] = (canon, new_cards, unsure)
    result, w2, fixes_all = _apply_fixes(im, pls, result, per, deck_limit, taken, deadline=deadline)
    warnings += w2
    return result, cost, warnings, fixes_all


def _consensus_reads(im, taken=None, temperature=0, timeout=240, models=None):
    """Консилиум, чтение: три модели разных семейств читают всё фото параллельно
    (P_WHOLE). Возвращает (answers, cost, failed): answers — [(модель, pls в формате
    _whole_players)], failed — [{model, error}]. Сеть не бросает — ошибки в failed.
    timeout — сколько ждать каждый голос (бюджет ступени: опоздавший — не ответивший)."""
    def one(m):
        try:
            pls, c = _whole_players(im, temperature=temperature, taken=taken, model=m,
                                    timeout=timeout)
            return m, pls, c or 0.0, None
        except Exception as e:
            return m, None, 0.0, '%s: %s' % (type(e).__name__, e)

    ms = tuple(models) if models else CONSENSUS_MODELS
    with ThreadPoolExecutor(max_workers=len(ms)) as ex:
        rows = list(ex.map(one, ms))
    answers, cost, failed = [], 0.0, []
    for m, pls, c, err in rows:
        cost += c
        if err or not pls:
            failed.append({'model': MODEL_TITLES.get(m, m), 'error': err or 'расклады не найдены'})
            continue
        answers.append((m, pls))
    return answers, cost, failed


def _consensus_round(im, taken=None, temperature=0, budget=None, models=None):
    """Консилиум: три модели читают фото, голосуют по каждой карте; спор решают цвет
    пикселей и кроп-переспрос, дубли — _apply_fixes. Возвращает
    (result, cost, warnings, fixes, info) — result в формате recognize['players'].
    budget — сколько секунд максимум длится ступень (голоса + переспросы): без него
    один медленный голос или серия переспросов растягивают шаг на минуты."""
    t_start = time.time()
    deadline = t_start + (budget if budget else CONSENSUS_BUDGET)
    answers, cost, failed = _consensus_reads(im, taken=taken, temperature=temperature,
                                             timeout=max(5.0, deadline - time.time()),
                                             models=models)
    warnings = ['%s: чтение не удалось (%s)' % (f['model'], f['error'][:120]) for f in failed]
    info = {'models': [MODEL_TITLES.get(m, m) for m, _ in answers],
            'failed': failed, 'votes': {}, 'unsure': [], 'seconds': 0.0}
    if not answers:
        warnings.append('консилиум: ни одна модель не прочла фото')
        info['seconds'] = round(time.time() - t_start, 1)
        return [], cost, warnings, [], info

    order = {m: k for k, m in enumerate(tuple(models) if models else CONSENSUS_MODELS)}

    def full(pls):
        return [p for p in pls if p.get('lines') and len(p.get('cards') or []) == 13]

    # базовое чтение — где больше полных раскладов (при равенстве — первое по CONSENSUS_MODELS)
    base_m, base_pls = max(answers, key=lambda a: (len(full(a[1])), -order.get(a[0], 9)))
    full_base = full(base_pls)
    result = [{'position': p['position'], 'top': p['lines']['top'], 'mid': p['lines']['mid'],
               'bot': p['lines']['bot'], 'bbox': p['bbox']} for p in full_base]
    info['base'] = MODEL_TITLES.get(base_m, base_m)
    if len(result) != len(base_pls):
        warnings.append('консилиум: не у всех раскладов 13 карт')
        info['seconds'] = round(time.time() - t_start, 1)
        return result, cost, warnings, [], info

    # голоса по раскладам: полные чтения других моделей той же позиции
    others = [(m, full(pls)) for m, pls in answers if m != base_m]
    per = {}
    for i, p in enumerate(full_base):
        try:
            canon = _cards_canon(p['cards'])
        except Exception:
            warnings.append('%s: расклад не разобрать по линиям' % p['position'])
            continue
        extra, who = [], []
        for m, pls in others:
            cand = next((q for q in pls if q['position'] == p['position']), None)
            if cand is None and len(full_base) == 1 and len(pls) == 1:
                cand = pls[0]
            if cand is not None and len(cand.get('cards') or []) == 13:
                try:
                    extra.append([c[0] for c in _cards_canon(cand['cards'])])
                    who.append(MODEL_TITLES.get(m, m))
                except Exception:
                    pass
        new_cards, fx, unsure = _reconcile_multi(im, canon, extra, deadline=deadline, taken=taken)
        per[i] = (canon, new_cards, unsure)
        # разногласие голосов: позиции, где варианты чтений разошлись (до свода)
        disagree = sum(1 for j in range(len(canon))
                       if len({canon[j][0]} | {e[j] for e in extra if len(e) == len(canon)}) > 1)
        info['votes'][p['position']] = {'who': [MODEL_TITLES.get(base_m, base_m)] + who,
                                        'disagree': disagree, 'fixes': fx, 'unsure': list(unsure)}
        info['unsure'] += [p['position'] + ': ' + u for u in unsure]

    if per:
        result, w2, fixes = _apply_fixes(im, base_pls, result, per, 2 if len(result) > 4 else 1, taken,
                                         deadline=deadline)
        warnings += w2
    else:
        fixes = []
    # Неуверенные масти — тоже проблема для эскалации: голоса разошлись, цвет пикселей
    # и кроп-переспрос не решили, какая масть на фото. Без этого лестница считала такой
    # ответ «чистым» и останавливалась на первой ступени.
    unsure_cnt = 0
    for w in warnings:
        if 'масть не подтверждена: ' in w:
            unsure_cnt += len(w.split('масть не подтверждена: ', 1)[1].split(', '))
    info['unsure_count'] = len(info['unsure']) + unsure_cnt
    info['seconds'] = round(time.time() - t_start, 1)
    return result, cost, warnings, fixes, info


def recognize(raw_jpeg, taken=None, progress=None, alt_jpeg=None):
    """taken — карты, уже выложенные у других игроков: повтор такой карты
    в этом раскладе = ошибка чтения (одна колода 52 карты).
    progress — колбэк(ход эскалации) для оповещения клиента: {'try','max','stage','problems','seconds'}.
    alt_jpeg — второй кадр серии: при эскалации читаем его (другой момент, другой смаз/блик)."""
    t0 = time.time()
    im = Image.open(io.BytesIO(raw_jpeg)).convert('RGB')
    # EXIF-поворот
    try:
        from PIL import ImageOps
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    im_alt = None
    if alt_jpeg:
        try:
            cand = Image.open(io.BytesIO(alt_jpeg)).convert('RGB')
            try:
                from PIL import ImageOps
                cand = ImageOps.exif_transpose(cand)
            except Exception:
                pass
            im_alt = cand      # размер не сверяем: кропы и bbox считаются по своему кадру
        except Exception:
            im_alt = None
    ladder = _escalation_ladder(im_alt is not None)
    steps_list = _ladder_steps(ladder)
    first_model = MODEL_TITLES.get(ladder[0][1], ladder[0][1])
    cost_box = [0.0]
    warnings = []
    best = None          # (проблем, результат, путь, pls, deck_limit) — лучшая попытка
    tried = 0
    attempts = []        # пройденные ступени: [{no, model, label, mode, result, seconds}]
    win_model = {'m': ''}
    consensus_box = {}
    farm_box = {}        # локальный голос фермы: {pls, seconds} | {error}

    def att(no, model, label, mode, result, step_t0, problems=None):
        """Запомнить попытку (ступень лестницы) для ответа и журнала."""
        rec = {'no': no, 'model': MODEL_TITLES.get(model, model or ''), 'label': label,
               'mode': mode, 'result': result,
               'seconds': round(time.time() - (step_t0 or t0), 1)}
        if problems is not None:
            rec['problems'] = problems
        attempts.append(rec)

    def _finish(d):
        """Добавить к ответу след лестницы: модель-победитель, все модели и попытки."""
        d['model'] = win_model['m'] or (attempts[-1]['model'] if attempts else first_model)
        d['first_model'] = first_model
        d['models'] = [a['model'] for a in attempts]
        d['attempts'] = attempts
        d['verify_model'] = (CONSENSUS_TITLE if any(a.get('mode') == 'consensus' for a in attempts)
                             else MODEL_TITLES.get(MODEL_VERIFY, MODEL_VERIFY))
        d['consensus'] = consensus_box.get('info')
        fb = farm_box
        if fb:
            d['farm'] = {'model': FARM_TITLE,
                         'ok': bool(fb.get('pls')),
                         'seconds': fb.get('seconds'),
                         'players': sum(1 for q in (fb.get('pls') or []) if q.get('lines')),
                         'error': fb.get('error')}
        return d

    def cost_add(c):
        cost_box[0] += c

    def note(no, stage, problems=None, model=None, est=None, step_t0=None):
        """Оповестить клиента о ходе эскалации (если задан job): ступень, модель,
        время с начала и в текущей ступени, оценка ступени (для прогресс-бара)."""
        if not progress:
            return
        try:
            progress({'try': no, 'max': len(ladder), 'stage': stage,
                      'problems': problems, 'seconds': round(time.time() - t0, 1),
                      'model': MODEL_TITLES.get(model, model or ''),
                      'step_seconds': round(time.time() - (step_t0 or t0), 1),
                      'step_est': est or 9, 'steps': steps_list,
                      'verify': (CONSENSUS_TITLE if model == 'consensus'
                                 else MODEL_TITLES.get(MODEL_VERIFY, MODEL_VERIFY)),
                      'farm': bool(farm_key())})
        except Exception:
            pass

    def clean_result(result, deck_limit, pls=None, path='whole', stage='', cur_im=None, model=None,
                     extra=0, farm=None):
        """0 проблем -> верификация мастей и готовый ответ; иначе None.
        extra — дополнительные проблемы, которых не видно по картам (напр. неподтверждённая масть).
        farm — локальный голос фермы (третий голос при сверке мастей на ступени whole)."""
        sc = _problem_score(result, deck_limit, taken, extra)
        if sc:
            return None, sc
        if path == 'whole':
            result, c3, w3, fixes = _verify_suits(cur_im or im, pls, result, deck_limit, taken, farm=farm,
                                                 deadline=deadline)
            cost_add(c3)
            warnings.extend(w3)
            if fixes:
                log_event({'event': 'suit_fixes', 'fixes': fixes})
            # Неподтверждённая масть (голоса разошлись, цвет и переспрос не решили) —
            # тоже проблема: ступень не положительная, лестница идёт дальше (консилиум,
            # кропы Pro). Раньше такая карта молча оставалась с первой догадкой.
            unc = _unsure_from_warnings(w3)
            if unc:
                return None, unc
        win_model['m'] = MODEL_TITLES.get(model, model or '')
        return {'ok': True, 'players': result, 'warnings': sorted(set(warnings)), 'path': path,
                'tries': tried, 'escalated': tried > 2,
                'seconds': round(time.time() - t0, 1), 'cost': round(cost_box[0], 2)}, 0

    # Лестница эскалации: быстрый путь (whole) -> второй кадр серии (или повтор) -> другая модель
    # -> кропы -> кропы со второго кадра. Останавливаемся на первом положительном результате.
    # Время — не больше ESC_DEADLINE на всё распознавание: новая ступень не стартует, если
    # на неё осталось меньше 5 с.
    deadline = t0 + ESC_DEADLINE
    for step, (mode, model, temp, label, use_alt, est) in enumerate(ladder):
        if step and deadline - time.time() < 5:
            warnings.append('эскалация остановлена по времени (%d с)' % ESC_DEADLINE)
            break
        tried = step + 1
        step_t0 = time.time()
        cur_im = im_alt if (use_alt and im_alt is not None) else im
        note(tried, label, None, model, est, step_t0)
        if mode == 'consensus':
            result, c, w2, fixes5, cinfo = _consensus_round(
                cur_im, taken=taken, temperature=temp, budget=max(5.0, deadline - time.time()))
            consensus_box['info'] = cinfo
            cost_add(c)
            warnings.extend(w2)
            if fixes5:
                log_event({'event': 'suit_fixes', 'fixes': fixes5})
            log_event({'event': 'consensus', 'attempt': tried, 'models': cinfo.get('models'),
                       'failed': cinfo.get('failed'), 'votes': cinfo.get('votes'),
                       'seconds': cinfo.get('seconds')})
            if not result:
                att(tried, model, label, mode, 'empty', step_t0)
                continue
            deck_limit = 2 if len(result) > 4 else 1
            unc = int(cinfo.get('unsure_count') or 0)
            done, sc = clean_result(result, deck_limit, path='consensus', stage=label,
                                    cur_im=cur_im, model=model, extra=unc)
            if done:
                att(tried, model, label, mode, 'ok', step_t0)
                done['cost'] = round(cost_box[0], 2)
                return _finish(done)
            att(tried, model, label, mode, 'problems', step_t0, sc)
            note(tried, label, 'проблем: %d' % sc, model, est, step_t0)
            if best is None or sc < best[0]:
                best = (sc, result, 'consensus', None, deck_limit)
            continue
        if mode == 'whole':
            # Локальный голос фермы (бесплатно, 5-8 с) стартует ПАРАЛЛЕЛЬНО с облачным
            # чтением: к моменту сверки мастей он уже готов и даёт третий голос.
            fth = None
            if step == 0 and farm_key():
                def _farm_job():
                    try:
                        fpls, fsec = _farm_players(cur_im, taken=taken)
                        farm_box.update(pls=fpls, seconds=fsec)
                        log_event({'event': 'farm_read', 'seconds': fsec, 'players': len(fpls),
                                   'full': sum(1 for q in fpls if q.get('lines'))})
                    except Exception as e:
                        farm_box['error'] = '%s: %s' % (type(e).__name__, e)
                        log_event({'event': 'farm_error', 'error': farm_box['error']})
                fth = threading.Thread(target=_farm_job, daemon=True)
                fth.start()
            try:
                pls, c = _whole_players(cur_im, temperature=temp, taken=taken, model=model,
                                        timeout=max(5.0, deadline - time.time()))
            except Exception as e:
                log_event({'event': 'whole_error', 'attempt': tried, 'model': model,
                           'error': '%s: %s' % (type(e).__name__, e),
                           'raw': ' '.join((getattr(e, 'raw', '') or '').split())[:400]})
                warnings.append('%s: %s' % (label, e))
                att(tried, model, label, mode, 'error', step_t0)
                continue
            cost_add(c)
            if fth is not None:
                # ждём локальный голос не дольше дедлайна: ферма не должна тянуть шаг за 30 с
                fth.join(max(0.5, min(FARM_TIMEOUT - (time.time() - step_t0),
                                     deadline - time.time())))
            farm_pls = farm_box.get('pls')
            if not pls:
                warnings.append(label + ': расклады не найдены')
                att(tried, model, label, mode, 'empty', step_t0)
                continue
            result = [{'position': p['position'], 'top': p['lines']['top'], 'mid': p['lines']['mid'],
                       'bot': p['lines']['bot'], 'bbox': p['bbox']}
                      for p in pls if p['lines']]
            if len(result) != len(pls):
                warnings.append(label + ': не у всех раскладов 13 карт')
                att(tried, model, label, mode, 'cards', step_t0)
                continue
            deck_limit = 2 if len(result) > 4 else 1
            done, sc = clean_result(result, deck_limit, pls=pls, path='whole', stage=label, cur_im=cur_im,
                                    model=model, farm=farm_pls)
            if done:
                att(tried, model, label, mode, 'ok', step_t0)
                done['cost'] = round(cost_box[0], 2)
                return _finish(done)
            att(tried, model, label, mode, 'problems', step_t0, sc)
            note(tried, label, 'проблем: %d' % sc, model, est, step_t0)
            if best is None or sc < best[0]:
                best = (sc, result, 'whole', pls, deck_limit)
            continue
        # режим 'crops': bbox + кроп на каждого (pro-модель) — медленно, но точнее
        result, c2, w2 = _recognize_crops(cur_im, taken=taken, temperature=temp, deadline=deadline)
        cost_add(c2)
        warnings.extend(w2)
        deck_limit = 2 if len(result) > 4 else 1
        done, sc = clean_result(result, deck_limit, path='crops', stage=label, cur_im=cur_im, model=model)
        if done:
            att(tried, model, label, mode, 'ok', step_t0)
            done['cost'] = round(cost_box[0], 2)
            return _finish(done)
        att(tried, model, label, mode, 'problems', step_t0, sc)
        note(tried, label, 'проблем: %d' % sc, model, est, step_t0)
        if best is None or sc < best[0]:
            best = (sc, result, 'crops', None, deck_limit)

    # Лестница кончилась, положительного результата нет — отдаём лучшую попытку с предупреждением.
    if best:
        sc, result, path, pls, deck_limit = best
        if not result:
            warnings.append('расклады не найдены даже после эскалации — переснимите стол')
        else:
            warnings.append('эскалация не дала чистого результата (проблем: %d) — проверьте расклад вручную' % sc)
        return _finish({'ok': True, 'players': result, 'warnings': sorted(set(warnings)), 'path': path,
                        'tries': tried, 'escalated': True,
                        'seconds': round(time.time() - t0, 1), 'cost': round(cost_box[0], 2)})
    return _finish({'ok': True, 'players': [], 'warnings': sorted(set(warnings)), 'path': 'crops',
                    'tries': tried, 'escalated': tried > 2,
                    'seconds': round(time.time() - t0, 1), 'cost': round(cost_box[0], 2)})


def _recognize_crops(im, taken=None, temperature=0, deadline=None):
    def _tmo():
        return max(5.0, deadline - time.time()) if deadline is not None else 240
    """Старый путь: bbox всех раскладов (pro) + кроп на каждого + ретраи дублей."""
    W, H = im.size
    cost = 0.0
    warnings = []

    txt, c = ask([{'type': 'text', 'text': P_BBOX}, img_block(im, 1200)], model=MODEL_PRO, timeout=_tmo())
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
        ct, c2 = ask([{'type': 'text', 'text': P_CARDS + taken_hint(taken)}, img_block(crop, 1400)],
                     model=MODEL_PRO, temperature=temperature, timeout=_tmo())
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

    bad = _issues(result, deck_limit, taken)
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
                             for c in pl['top'] + pl['mid'] + pl['bot'] if c != '??'} | set(taken or []))
            hint = P_CARDS + '\nУ других игроков уже есть карты: ' + ', '.join(others) + \
                ' — этих карт в данной руке быть не может.'
            ct, c2 = ask([{'type': 'text', 'text': hint}, img_block(crop, 1400)],
                         temperature=0.35, model=MODEL_PRO, timeout=_tmo())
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
            if len(_issues(trial, deck_limit, taken)) < len(_issues(result, deck_limit, taken)):
                result[i].update(cand)

    # проверки: дубли сверх доступных колод (включая карты других игроков) и '??'
    seen = {}
    for i, pl in enumerate(result):
        allc = pl['top'] + pl['mid'] + pl['bot']
        for card in allc:
            if card == '??':
                warnings.append('непрочитанная карта у ' + pl['position'])
                continue
            seen.setdefault(card, []).append(i)
    for card, owners in seen.items():
        busy = owners + ([-1] * sum(1 for c in (taken or []) if c == card))
        if len(busy) > deck_limit:
            positions = ', '.join(result[i]['position'] for i in owners)
            if -1 in busy:
                positions += ' (карта уже выложена у другого игрока)'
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



# ───────────────────────── голос Алисы: итоги раунда и серии ─────────────────────────
# Колонка «Яндекс Станция Миди» в HA (компонент yandex_station): текст произносится
# вызовом media_player.play_media с media_content_type: text (tts.* в этой сборке — пустышка).
# Голос включается сам: как только в общем состоянии появляется новая запись в deals
# (итоги раунда) или в closed (итоги серии) — короткая фраза уходит на колонку.
# Фраза ≤ 90 знаков: станция молча обрезает хвост длинного текста.
# Выключить голос: переменная окружения OFC_ALICE=off.
ALICE_ENTITY = os.environ.get('OFC_ALICE_ENTITY') or 'media_player.yandex_station_r10sd7c00an5vg'
ALICE_HA_URL = (os.environ.get('OFC_HA_URL') or 'http://192.168.1.246:8123').rstrip('/')
ALICE_TOKEN_FILE = os.environ.get('OFC_HA_TOKEN_FILE') or os.path.expanduser('~/.hermes/secrets/ha_token')
ALICE_LOG = os.path.join(STATE_DIR, 'ofc-alice.log')
ALICE_MAX = int(os.environ.get('OFC_ALICE_MAX') or 90)
ALICE_OFF = (os.environ.get('OFC_ALICE') or '').strip().lower() in ('off', '0', 'no', 'false')
ALICE_LOCK = threading.Lock()


def _alice_log(event, text, ok, err=''):
    try:
        rec = {'ts': time.strftime('%Y-%m-%d %H:%M:%S'), 'event': event,
               'text': text, 'ok': bool(ok)}
        if err:
            rec['error'] = err
        with ALICE_LOCK, open(ALICE_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


def alice_say(text):
    """Произнести текст на колонке Алисы. Возвращает (ok, error)."""
    text = ' '.join(str(text or '').split())
    if not text:
        return False, 'пустой текст'
    if ALICE_OFF:
        return False, 'голос выключен (OFC_ALICE)'
    text = text[:ALICE_MAX]
    try:
        with open(ALICE_TOKEN_FILE, encoding='utf-8') as f:
            tok = f.read().strip()
    except OSError as e:
        _alice_log('say', text, False, 'нет токена HA: %s' % e)
        return False, 'нет токена HA'
    if not tok:
        return False, 'пустой токен HA'
    body = json.dumps({'entity_id': ALICE_ENTITY, 'media_content_id': text,
                       'media_content_type': 'text'}).encode('utf-8')
    req = urllib.request.Request(ALICE_HA_URL + '/api/services/media_player/play_media',
                                 data=body, headers={'Authorization': 'Bearer ' + tok,
                                                     'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except Exception as e:
        _alice_log('say', text, False, '%s: %s' % (type(e).__name__, e))
        return False, '%s: %s' % (type(e).__name__, e)
    _alice_log('say', text, True, '')
    return True, ''


def _alice_ru(n, a, b, c):
    """Склонение после числа: 1 очко / 2 очка / 5 очков."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return a
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return b
    return c


def _alice_pts(n):
    return '%d %s' % (n, _alice_ru(n, 'очко', 'очка', 'очков'))


def _alice_signed(n):
    if n > 0:
        return 'плюс %d' % n
    if n < 0:
        return 'минус %d' % -n
    return 'ноль'


def _alice_fit(head, items, sep=', '):
    """Собрать фразу из head и кусков items в пределах ALICE_MAX; что не влезло — «и ещё N»."""
    parts, length = [], len(head)
    for k, s in enumerate(items):
        add = len(s) + (len(sep) if parts else 0)
        rest_after = len(items) - k - 1
        reserve = 0 if rest_after == 0 else len(', и ещё %d' % rest_after)
        if length + add + reserve > ALICE_MAX:
            break
        parts.append(s)
        length += add
    text = head + sep.join(parts)
    rest = len(items) - len(parts)
    if rest > 0 and text:
        text += ', и ещё %d' % rest
    return text[:ALICE_MAX]


def alice_deal_phrase(names, scores):
    """Фраза итогов раунда: «Раунд: Сергей плюс 13, Ира плюс 14, Влад минус 1, Мила минус 26»."""
    names = names or []
    items = []
    for i, sc in enumerate(scores or []):
        if isinstance(sc, bool) or not isinstance(sc, (int, float)):
            continue
        sc = int(round(sc))
        nm = names[i].strip() if i < len(names) and isinstance(names[i], str) and names[i].strip() \
            else 'Игрок %d' % (i + 1)
        items.append((sc, nm))
    if not items:
        return ''
    items.sort(key=lambda x: -x[0])
    return _alice_fit('Раунд. ', ['%s %s' % (nm, _alice_signed(sc)) for sc, nm in items])


def alice_series_phrase(rec):
    """Фраза итогов серии: «Серия закрыта. Победитель Сергей, 82 очка. Ира 74, Влад 51, Мила 12»."""
    rec = rec if isinstance(rec, dict) else {}
    names = rec.get('names') or []
    totals = rec.get('totals') or []
    items = []
    for i, t in enumerate(totals):
        if isinstance(t, bool) or not isinstance(t, (int, float)):
            continue
        t = int(round(t))
        nm = names[i].strip() if i < len(names) and isinstance(names[i], str) and names[i].strip() \
            else 'Игрок %d' % (i + 1)
        items.append((t, nm))
    if not items:
        return ''
    items.sort(key=lambda x: -x[0])
    top = items[0][0]
    winners = [nm for t, nm in items if t == top]
    if len(winners) == 1:
        head = 'Серия закрыта. Победитель %s, %s. ' % (winners[0], _alice_pts(top))
        rest = items[1:]
    else:
        head = 'Серия закрыта. Ничья: %s по %s. ' % (' и '.join(winners), _alice_pts(top))
        rest = [x for x in items if x[0] != top]
    if not rest:
        return head.strip()[:ALICE_MAX]
    pieces = []
    for t, nm in rest:
        pieces.append('%s %s' % (nm, ('минус %d' % -t) if t < 0 else str(t)))
    return _alice_fit(head, pieces)


def alice_after_state_change(old_state, new_state):
    """Озвучить итоги новой раздачи или закрытой серии по изменению общего состояния.
    Запись с новым id в deals — итоги раунда, в closed — итоги серии; правка
    существующей записи (тот же id) голосом не читается."""
    if ALICE_OFF or not isinstance(new_state, dict):
        return
    try:
        old_state = old_state if isinstance(old_state, dict) else {}
        if not old_state:
            return          # самый первый state — тихо, без озвучки истории
        old_closed = {c.get('id') for c in (old_state.get('closed') or []) if isinstance(c, dict)}
        old_deals = {d.get('id') for d in (old_state.get('deals') or []) if isinstance(d, dict)}
        fresh_closed = [c for c in (new_state.get('closed') or [])
                        if isinstance(c, dict) and c.get('id') not in old_closed]
        fresh_deals = [d for d in (new_state.get('deals') or [])
                       if isinstance(d, dict) and d.get('id') not in old_deals]
        text = ''
        if fresh_closed:
            text = alice_series_phrase(fresh_closed[-1])
        elif fresh_deals:
            text = alice_deal_phrase(new_state.get('names') or [], fresh_deals[-1].get('scores') or [])
        if text:
            threading.Thread(target=alice_say, args=(text,), daemon=True).start()
    except Exception as e:
        _alice_log('hook_error', '', False, '%s: %s' % (type(e).__name__, e))


# ───────────────────────── устройства и приглашения ─────────────────────────
# Схема: сервер выдаёт устройству секретный токен в HttpOnly-cookie и помнит,
# к какому игроку оно привязано. Клиент больше не сообщает «кто он» — личность
# берётся из cookie. Новое устройство попадает внутрь только двумя путями:
#   1) по одноразовой ссылке-приглашению от ведущего (POST /api/invite -> /#invite=CODE);
#   2) по запросу на привязку (POST /api/claim) — ждёт подтверждения ведущего.
# Приглашения, устройства и токены (только sha256) лежат в ofc-devices.json.


def _dev_load():
    try:
        with open(DEVICES_PATH, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get('devices'), list):
        d['devices'] = []
    if not isinstance(d.get('invites'), list):
        d['invites'] = []
    return d


def _dev_save(d):
    os.makedirs(os.path.dirname(DEVICES_PATH), exist_ok=True)
    tmp = DEVICES_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, DEVICES_PATH)


def _th(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def _add_device(d, player, label='', status='active'):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    dev = {'id': secrets.token_hex(4), 'th': _th(token), 'player': player,
           'label': (label or '').strip()[:60], 'status': status, 'created': now, 'last': now}
    d['devices'].append(dev)
    return dev, token


def create_invite(player, label=''):
    """Одноразовое приглашение на игрока (player=None — «гость», только просмотр)."""
    code = secrets.token_urlsafe(9)
    now = int(time.time())
    with DEV_LOCK:
        d = _dev_load()
        d['invites'] = [i for i in d['invites'] if not i.get('used') and i.get('exp', 0) > now]
        d['invites'].append({'code': code, 'player': player, 'label': (label or '').strip()[:40],
                             'exp': now + INVITE_TTL, 'created': now})
        _dev_save(d)
    base = _public_url() or ('http://%s:8100/' % (_lan_ip() or '127.0.0.1'))
    return code, base.rstrip('/') + '/#invite=' + code


def accept_invite(code, label='', th=None):
    """Гасит приглашение и создаёт активное устройство. Возвращает (dev, token, error)."""
    code = (code or '').strip()
    now = int(time.time())
    with DEV_LOCK:
        d = _dev_load()
        inv = next((i for i in d['invites'] if i.get('code') == code), None)
        if not inv:
            return None, None, 'приглашение не найдено'
        if inv.get('used'):
            return None, None, 'приглашение уже использовано'
        if inv.get('exp', 0) <= now:
            return None, None, 'приглашение истекло — попросите новое'
        inv['used'] = now
        # тот же браузер уже имеет запись (pending после claim или старое устройство) —
        # переиспользуем её, иначе в списке появятся два устройства на одном телефоне
        dev, token = _reuse_device(d, th, inv.get('player'), label or inv.get('label') or '', 'active')
        if dev is None:
            dev, token = _add_device(d, inv.get('player'), label or inv.get('label') or '', 'active')
        _dev_save(d)
    # приглашение на новый слот («Пригласить нового игрока») — стол расширяется по факту входа
    try:
        _grow_state_for(inv.get('player'))
    except Exception:
        pass
    return dict(dev), token, None


def _cookie_th(handler):
    """sha256 токена из cookie запроса (или None). Нужен, чтобы вход по ПИН/приглашению
    переиспользовал запись того же браузера, а не плодил в списке устройства-дубли."""
    raw = handler.headers.get('Cookie') or ''
    for part in raw.split(';'):
        k, _, v = part.strip().partition('=')
        if k == COOKIE_NAME and v.strip():
            return _th(v.strip())
    return None


def _reuse_device(d, th, player, label, status):
    """Переиспользовать запись устройства этого браузера (по cookie): обновить привязку
    и выдать новый токен. Возвращает (dev, token) или (None, None), если записи нет."""
    if not th:
        return None, None
    dev = next((x for x in d['devices'] if x.get('th') == th), None)
    if not dev:
        return None, None
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    dev['th'] = _th(token)
    dev['player'] = player
    dev['label'] = (label or dev.get('label') or '').strip()[:60]
    dev['status'] = status
    dev['created'] = now
    dev['last'] = now
    return dev, token


def claim_device(player, label='', th=None):
    """Запрос на привязку уже играющего устройства — ждёт подтверждения ведущего."""
    now = int(time.time())
    with DEV_LOCK:
        d = _dev_load()
        d['devices'] = [x for x in d['devices'] if not (x.get('status') == 'pending' and now - int(x.get('created') or 0) > 24 * 3600)]
        # уже активное устройство этого браузера не понижаем до pending и не дублируем
        cur = next((x for x in d['devices'] if th and x.get('th') == th), None)
        if cur is not None and cur.get('status') == 'active':
            return dict(cur), None
        dev, token = _reuse_device(d, th, player, label, 'pending')
        if dev is None:
            dev, token = _add_device(d, player, label, 'pending')
        _dev_save(d)
        return dict(dev), token


# ── запасной вход по ПИН-коду (когда приглашение потерялось/истекло/не подошло) ──
# ПИН задаётся CLI (`server.py pin 1313`), в ofc-devices.json лежит только sha256.
# Введя ПИН, устройство выбирает игрока (или «гость») и становится активным.
# После 5 неверных попыток с одного IP — пауза 60 с.
PIN_FAILS = {}          # ip -> (fails, until)
PIN_FAILS_GLOBAL = [0, 0]   # [fails, until] — дробление попыток по IP не уводит от паузы
PIN_FAIL_MAX = 5
PIN_FAIL_LOCK = 60
PIN_GLOBAL_MAX = 40
PIN_GLOBAL_LOCK = 300

_IP_RE = re.compile(r'^[0-9a-fA-F:.]{1,45}$')


def _client_ip(handler):
    """Реальный IP клиента: за nginx — из X-Real-IP, иначе адрес соединения."""
    ip = (handler.headers.get('X-Real-IP') or '').strip()
    if ip and _IP_RE.match(ip):
        return ip
    return (handler.client_address or ('',))[0]


def _pin_hash(pin):
    return hashlib.sha256(('ofc-pin:' + str(pin)).encode()).hexdigest()


def set_pin(pin):
    with DEV_LOCK:
        d = _dev_load()
        d['pin_sha'] = _pin_hash(pin)
        _dev_save(d)


def pin_enabled():
    try:
        return bool(_dev_load().get('pin_sha'))
    except Exception:
        return False


def pin_check(pin, ip=''):
    """Проверка ПИН. Возвращает (ok, error_text, wait_seconds)."""
    now = time.time()
    gfails, guntil = PIN_FAILS_GLOBAL
    if guntil and guntil > now:
        return False, 'слишком много попыток — подождите %d с' % int(guntil - now + 1), int(guntil - now + 1)
    if guntil:
        PIN_FAILS_GLOBAL[0] = 0
        PIN_FAILS_GLOBAL[1] = 0
    fails, until = PIN_FAILS.get(ip, (0, 0))
    if until and until > now:
        return False, 'слишком много попыток — подождите %d с' % int(until - now + 1), int(until - now + 1)
    if until:
        fails, until = 0, 0
    want = _dev_load().get('pin_sha') or ''
    if not want:
        return False, 'вход по ПИН-коду не настроен', 0
    if secrets.compare_digest(_pin_hash(str(pin or '').strip()), want):
        PIN_FAILS.pop(ip, None)
        PIN_FAILS_GLOBAL[0] = 0
        return True, None, 0
    fails += 1
    PIN_FAILS_GLOBAL[0] += 1
    if PIN_FAILS_GLOBAL[0] >= PIN_GLOBAL_MAX:
        PIN_FAILS_GLOBAL[0] = 0
        PIN_FAILS_GLOBAL[1] = now + PIN_GLOBAL_LOCK
    if fails >= PIN_FAIL_MAX:
        PIN_FAILS.pop(ip, None)
        PIN_FAILS[ip] = (0, now + PIN_FAIL_LOCK)
        return False, 'неверный ПИН; пауза %d с' % PIN_FAIL_LOCK, PIN_FAIL_LOCK
    PIN_FAILS[ip] = (fails, 0)
    return False, 'неверный ПИН', 0


def pin_login(player, label='', th=None):
    """Активное устройство, привязанное к выбранному игроку (player=None — гость)."""
    with DEV_LOCK:
        d = _dev_load()
        dev, token = _reuse_device(d, th, player, label, 'active')
        if dev is None:
            dev, token = _add_device(d, player, label, 'active')
        _dev_save(d)
    return dict(dev), token


def session_of(handler):
    """Устройство по cookie (или None, None)."""
    raw = handler.headers.get('Cookie') or ''
    tok = ''
    for part in raw.split(';'):
        k, _, v = part.strip().partition('=')
        if k == COOKIE_NAME:
            tok = v.strip()
            break
    if not tok:
        return None, None
    th = _th(tok)
    with DEV_LOCK:
        d = _dev_load()
        dev = next((x for x in d['devices'] if x.get('th') == th), None)
        if not dev:
            return None, None
        now = int(time.time())
        if now - int(dev.get('last') or 0) > 300:
            dev['last'] = now
            try:
                _dev_save(d)
            except Exception:
                pass
        return dict(dev), tok


def _seats_now():
    """Сколько мест за столом сейчас (из shared state; None — если state ещё нет)."""
    try:
        st = load_shared_state().get('state') or {}
    except Exception:
        st = {}
    n = st.get('seats')
    return n if isinstance(n, int) and not isinstance(n, bool) else None


def _grow_state_for(player):
    """Приглашение на слот за пределами стола расширяет стол: мест становится player+1."""
    if not isinstance(player, int) or isinstance(player, bool) or not (0 <= player < MAX_SEATS):
        return False
    with STATE_LOCK:
        d = load_shared_state()
        st = d.get('state')
        if not isinstance(st, dict):
            return False
        seats = st.get('seats') if isinstance(st.get('seats'), int) and not isinstance(st.get('seats'), bool) else MIN_SEATS
        if player < seats:
            return False
        new_seats = min(max(player + 1, MIN_SEATS), MAX_SEATS)
        names = list(st.get('names') or [])
        while len(names) < new_seats:
            names.append('Игрок %d' % (len(names) + 1))
        profiles = list(st.get('profiles') or [])
        while len(profiles) < new_seats:
            profiles.append({'photo': '', 'tg': ''})
        cur = st.get('cur') if isinstance(st.get('cur'), dict) else {}
        hands = list(cur.get('hands') or [])
        while len(hands) < new_seats:
            hands.append({'top': [], 'mid': [], 'bot': []})
        st['seats'] = new_seats
        st['names'] = names[:new_seats]
        st['profiles'] = profiles[:new_seats]
        cur['hands'] = hands[:new_seats]
        st['cur'] = cur
        d['state'] = st
        d['rev'] = int(d.get('rev') or 0) + 1
        save_shared_state(d)
    return True


def _host_of_state():
    try:
        st = load_shared_state().get('state') or {}
    except Exception:
        st = {}
    h = st.get('host')
    return h if isinstance(h, int) and not isinstance(h, bool) else None


def auth(handler, need_host=False, allow_guest=True):
    """Проверка прав. Возвращает (device, code, error_obj); code=0 — всё хорошо."""
    dev, _ = session_of(handler)
    if not dev:
        return None, 401, {'ok': False, 'error': 'устройство не привязано — попросите ведущего пригласить', 'need_invite': True}
    if dev.get('status') != 'active':
        return None, 403, {'ok': False, 'error': 'устройство ожидает подтверждения ведущего', 'pending': True}
    pl = dev.get('player')
    seats = _seats_now()
    if isinstance(pl, int) and not isinstance(pl, bool) and (pl < 0 or (seats is not None and pl >= seats)):
        return None, 403, {'ok': False, 'away': True, 'player': pl,
                           'error': 'игрок вне стола — место убрано; попросите ведущего вернуть за стол'}
    if not allow_guest and dev.get('player') is None:
        return None, 403, {'ok': False, 'error': 'гость — только просмотр'}
    if need_host and _host_of_state() != dev.get('player'):
        return None, 403, {'ok': False, 'error': 'это может только ведущий'}
    return dev, 0, None


def public_devices(d=None):
    d = d or _dev_load()
    now = int(time.time())
    out = []
    seats = _seats_now()
    for x in d.get('devices') or []:
        pl = x.get('player')
        away = bool(isinstance(pl, int) and not isinstance(pl, bool) and (pl < 0 or (seats is not None and pl >= seats)))
        out.append({'id': x.get('id'), 'player': None if away else pl, 'real_player': pl, 'label': x.get('label') or '',
                    'status': x.get('status') or 'active', 'created': x.get('created') or 0,
                    'last': x.get('last') or 0, 'away': away})
    out.sort(key=lambda x: (x['status'] != 'pending', x['created']))
    return out


MAX_SEATS = 8
MIN_SEATS = 2


def shared_state_post(body, dev):
    """Приём состояния от клиента с проверкой прав: игрок 0..7 меняет только свою руку, гость — чтение.
    Кто отправил — берётся из cookie-сессии устройства (dev), поле who в теле игнорируется."""
    who = dev.get('player')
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
            protected = ('closed', 'names', 'seats', 'profiles', 'startedAt', 'host', 'tgChat', 'bench', 'game', 'roster')
            if any(new_state.get(k) != cur_state.get(k) for k in protected):
                return 403, {'ok': False, 'error': 'эти поля меняет только ведущий', 'rev': cur['rev'], 'state': cur_state}
            # Белый список для не-ведущего: своя рука, cur.active, cur.line и журнал исправлений cur.fixes.
            # Всё остальное (cur.disputed / dealClosed / dealId / editingId и любые новые поля) — 403:
            # открытие и закрытие правки раунда идёт через /api/deal/edit и /api/deal/close.
            # Сравниваем снимок серверного state с подставленной разрешённой дельтой.
            expected = json.loads(json.dumps(cur_state))
            exp_cur = expected.setdefault('cur', {})
            exp_hands = exp_cur.setdefault('hands', [])
            if who < len(exp_hands) and who < len(new_hands):
                exp_hands[who] = new_hands[who]
            new_cur = new_state.get('cur') or {}
            if 'active' in new_cur:
                exp_cur['active'] = new_cur['active']
            if 'line' in new_cur:
                exp_cur['line'] = new_cur['line']
            if 'fixes' in new_cur:
                exp_cur['fixes'] = new_cur['fixes']
            # Начало нового раунда любым игроком: после автозакрытия первый, кто выложил карту,
            # снимает засчитанный раунд со стола (dealClosed=true -> false, dealId -> 0).
            # Разрешаем только если у этого игрока в руке появились карты.
            # Питфол (01.01.2027): у отставшего устройства в localStorage остаётся его рука
            # ТОЛЬКО ЧТО засчитанного раунда, и оно присылает снимок с dealClosed=false
            # (гонка после 409) — без проверки это снова выкладывало старый расклад на стол
            # и снимало автозакрытие («при старте раунда появился чужой расклад»).
            if ((cur_state.get('cur') or {}).get('dealClosed') is True):
                wh0_all = new_hands[who] if who < len(new_hands) else None
                has_cards = isinstance(wh0_all, dict) and bool(wh0_all.get('top') or wh0_all.get('mid') or wh0_all.get('bot'))
                if has_cards and new_cur.get('dealClosed') is True:
                    # при засчитанном раунде стол пуст — непустая рука это хвост прошлого раунда
                    return 403, {'ok': False, 'error': 'раунд уже засчитан — стол очищен',
                                 'rev': cur['rev'], 'state': cur_state}
                if (has_cards and new_cur.get('dealClosed') is False
                        and not (new_cur.get('dealId') or 0) and not new_cur.get('editingId')):
                    # рука совпала с рукой этого игрока в засчитанной записи -> это не новый раунд
                    closed_id = (cur_state.get('cur') or {}).get('dealId') or 0
                    old_hand = None
                    for dd in (cur_state.get('deals') or []):
                        if isinstance(dd, dict) and dd.get('id') == closed_id and isinstance(dd.get('hands'), list):
                            if who < len(dd['hands']):
                                old_hand = dd['hands'][who]
                            break
                    if old_hand is not None and _hand_sig(old_hand) == _hand_sig(wh0_all):
                        return 403, {'ok': False, 'error': 'раунд уже засчитан — стол очищен',
                                     'rev': cur['rev'], 'state': cur_state}
                    exp_cur['dealClosed'] = False
                    exp_cur['dealId'] = 0
            # Правка засчитанного раунда: не-ведущий может обновить ТОЛЬКО запись с id=cur.editingId
            # (руки/очки/рояльти/журнал), не добавляя и не удаляя записи серии.
            editing = (cur_state.get('cur') or {}).get('editingId') or 0
            if new_state.get('deals') != cur_state.get('deals'):
                deals_ok = False
                cd = cur_state.get('deals') or []
                nd = new_state.get('deals') or []
                if isinstance(editing, int) and not isinstance(editing, bool) and editing > 0 and len(cd) == len(nd):
                    diff = [k for k in range(len(cd)) if cd[k] != nd[k]]
                    if len(diff) == 1:
                        a, b = cd[diff[0]], nd[diff[0]]
                        if (isinstance(a, dict) and isinstance(b, dict)
                                and a.get('id') == editing and b.get('id') == editing):
                            allow = ('hands', 'scores', 'fantasy', 'fixes', 'ts', 'auto', 'manual')
                            if all(a.get(x) == b.get(x) for x in (set(a) | set(b)) if x not in allow):
                                # расклад в записи должен совпадать с текущими руками на столе
                                bh = b.get('hands') or []
                                deals_ok = (len(bh) == len(new_hands) and
                                            all(_hand_sig(bh[k]) == _hand_sig(new_hands[k]) for k in range(len(new_hands))))
                if not deals_ok:
                    return 403, {'ok': False, 'error': 'записи серии меняет только ведущий', 'rev': cur['rev'], 'state': cur_state}
                expected['deals'] = json.loads(json.dumps(nd))
            exp_cur.pop('ok', None)
            norm_new = json.loads(json.dumps(new_state))
            (norm_new.get('cur') or {}).pop('ok', None)
            if json.dumps(expected, sort_keys=True, ensure_ascii=False) != json.dumps(norm_new, sort_keys=True, ensure_ascii=False):
                return 403, {'ok': False, 'error': 'поля вне ваших прав', 'rev': cur['rev'], 'state': cur_state}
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
        alice_after_state_change(cur_state, new_state)
        return 200, {'ok': True, 'rev': cur['rev']}



def _cur_hands_norm(c):
    hands = c.get('hands') or []
    return hands if isinstance(hands, list) else []


def deal_edit_post(body, dev):
    """Открыть последний засчитанный раунд для правки — доступно любому игроку 0..7.
    Раунд считается закрытым, если начат новый раунд или серия закрыта: тогда 409."""
    who = dev.get('player')
    if not isinstance(who, int) or isinstance(who, bool) or not (0 <= who < MAX_SEATS):
        return 403, {'ok': False, 'error': 'гость — только просмотр'}
    want = body.get('deal_id') if isinstance(body, dict) else None
    with STATE_LOCK:
        cur = load_shared_state()
        state = cur.get('state') or {}
        deals = state.get('deals') or []
        if not isinstance(deals, list) or not deals:
            return 409, {'ok': False, 'error': 'серия закрыта — править нечего'}
        d = None
        if isinstance(want, int) and not isinstance(want, bool):
            for x in deals:
                if isinstance(x, dict) and x.get('id') == want:
                    d = x
        else:
            d = deals[-1] if isinstance(deals[-1], dict) else None
        if not isinstance(d, dict) or not isinstance(d.get('hands'), list):
            return 404, {'ok': False, 'error': 'раунд не найден'}
        if d is not deals[-1]:
            return 409, {'ok': False, 'error': 'раунд закрыт — уже начат следующий'}
        c = state.get('cur') or {}
        hands = _cur_hands_norm(c)
        if not c.get('dealClosed') and c.get('editingId') != d.get('id'):
            has_cards = any(isinstance(h, dict) and (h.get('top') or h.get('mid') or h.get('bot')) for h in hands)
            if has_cards:
                return 409, {'ok': False, 'error': 'раунд закрыт — начат новый'}
        src = d.get('hands') or []
        n = len(hands) if MIN_SEATS <= len(hands) <= MAX_SEATS else max(MIN_SEATS, len(src))
        new_hands = []
        for i in range(n):
            h = src[i] if i < len(src) and isinstance(src[i], dict) else {}
            new_hands.append({'top': list(h.get('top') or []),
                              'mid': list(h.get('mid') or []),
                              'bot': list(h.get('bot') or [])})
        c['hands'] = new_hands
        c['dealId'] = d.get('id')
        c['editingId'] = d.get('id')
        c['dealClosed'] = False
        c['fixes'] = list(d.get('fixes') or [])
        c['active'] = who
        c['line'] = 'top'
        state['cur'] = c
        cur['state'] = state
        cur['rev'] = int(cur.get('rev') or 0) + 1
        save_shared_state(cur)
        return 200, {'ok': True, 'rev': cur['rev'], 'state': state}


def deal_close_post(dev):
    """Закончить правку раунда и освободить стол под новый раунд — доступно любому игроку 0..7.
    Раунд при этом считается закрытым."""
    who = dev.get('player')
    if not isinstance(who, int) or isinstance(who, bool) or not (0 <= who < MAX_SEATS):
        return 403, {'ok': False, 'error': 'гость — только просмотр'}
    with STATE_LOCK:
        cur = load_shared_state()
        state = cur.get('state') or {}
        c = state.get('cur') or {}
        hands = _cur_hands_norm(c)
        did = c.get('dealId') or 0
        deals = state.get('deals') or []
        closed_now = any(isinstance(x, dict) and x.get('id') == did for x in deals) if did else False
        busy_new = (not c.get('editingId')) and (not c.get('dealClosed')) and not closed_now
        if busy_new:
            return 409, {'ok': False, 'error': 'правка не идёт', 'rev': cur['rev'], 'state': state}
        n = len(hands) if MIN_SEATS <= len(hands) <= MAX_SEATS else MIN_SEATS
        c['hands'] = [{'top': [], 'mid': [], 'bot': []} for _ in range(n)]
        c['active'] = 0
        c['line'] = 'top'
        c['fixes'] = []
        c['editingId'] = 0
        c['dealClosed'] = bool(closed_now)
        if not closed_now:
            c['dealId'] = 0
        state['cur'] = c
        cur['state'] = state
        cur['rev'] = int(cur.get('rev') or 0) + 1
        save_shared_state(cur)
        return 200, {'ok': True, 'rev': cur['rev'], 'state': state}


def _lan_ip():
    """IP хоста в домашней сети — для QR, если дашборд открыт по localhost."""
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.settimeout(0.5)
        # трюк для определения своего IP в LAN: UDP-соединение без пакетов
        sk.connect((os.environ.get('OFC_LAN_PROBE') or '192.168.1.1', 80))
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
        for k, v in (getattr(self, '_extra_headers', None) or []):
            self.send_header(k, v)
        self._extra_headers = []
        self.end_headers()
        self.wfile.write(data)

    def _cookie(self, token):
        secure = (self.headers.get('X-Forwarded-Proto') or '').lower() == 'https'
        c = '%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000' % (COOKIE_NAME, token)
        if secure:
            c += '; Secure'
        self._extra_headers = [('Set-Cookie', c)]

    def _json_body(self, limit=1024 * 1024):
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > limit:
            return None, 'плохое тело'
        try:
            body = json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception as e:
            return None, 'не JSON: %s' % e
        if not isinstance(body, dict):
            return None, 'нужен JSON-объект'
        return body, None

    def do_GET(self):
        if self.path.startswith('/api/recognize/stats'):
            dev, rcode, rerr = auth(self)
            if dev is None:
                self._send(rcode, rerr)
                return
            self._send(200, recognize_stats())
            return
        if self.path.startswith('/api/exp/progress'):
            dev, rcode, rerr = auth(self, allow_guest=False)
            if dev is None:
                self._send(rcode, rerr)
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            jid = (q.get('job') or [''])[0][:64]
            self._send(200, {'ok': True, 'job': EXP_JOBS.get(jid) or {'done': False, 'unknown': True}})
            return
        if self.path.startswith('/api/recognize/progress'):
            dev, rcode, rerr = auth(self, allow_guest=False)
            if dev is None:
                self._send(rcode, rerr)
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            jid = (q.get('job') or [''])[0][:64]
            j = RECOG_JOBS.get(jid)
            self._send(200, {'ok': True, 'job': j or {'done': False, 'unknown': True},
                             'now': round(time.time(), 2)})
            return
        if self.path.startswith('/api/health'):
            self._send(200, {'ok': True, 'service': 'ofc-recognizer', 'model': MODEL})
        elif self.path.startswith('/api/qr'):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            text = (q.get('text') or [''])[0][:300]
            if not text:
                self._send(400, {'ok': False, 'error': 'нет text'})
                return
            # если настроен публичный https-адрес — все QR ведут на него (ярлыки и гости);
            # raw=1 — отдать QR ровно на переданный текст (ссылки-приглашения)
            q_raw = (q.get('raw') or [''])[0] == '1'
            pub = _public_url()
            if q_raw:
                pass
            elif pub:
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
        elif self.path.startswith('/api/session'):
            dev, code, err = auth(self)
            if dev is None:
                # 200 с флагами — клиенту так проще: нужна привязка / ждём подтверждения
                out = {'ok': False, 'error': err.get('error')}
                if err.get('away'):
                    out['away'] = True
                    out['player'] = err.get('player')
                elif err.get('pending'):
                    out['pending'] = True
                else:
                    out['need_invite'] = True
                out['pin_login'] = pin_enabled()
                self._send(200, out)
                return
            self._send(200, {'ok': True, 'player': dev.get('player'), 'label': dev.get('label') or '',
                             'id': dev.get('id'),
                             'is_host': dev.get('player') is not None and _host_of_state() == dev.get('player')})
        elif self.path.startswith('/api/devices'):
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            self._send(200, {'ok': True, 'devices': public_devices(), 'me': dev.get('id')})
        elif self.path.startswith('/api/deal-photos'):
            # список фото раскладов в окне [from, to] (для спорной ситуации)
            dev, code, err = auth(self)
            if dev is None:
                self._send(code, err)
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            def _num(k):
                try:
                    return float((q.get(k) or [''])[0])
                except ValueError:
                    return None
            self._send(200, {'ok': True, 'photos': find_deal_photos(_num('from'), _num('to'))})
        elif self.path.startswith('/api/deal-photo'):
            # само фото (jpeg) по id из index.json
            dev, code, err = auth(self)
            if dev is None:
                self._send(code, err)
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            data = deal_photo_bytes((q.get('id') or [''])[0])
            if not data:
                self._send(404, {'ok': False, 'error': 'фото не найдено (хранятся последние)'})
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'private, max-age=3600')
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith('/api/state'):
            dev, code, err = auth(self)
            if dev is None:
                self._send(code, err)
                return
            d = load_shared_state()
            self._send(200, {'ok': True, 'rev': d['rev'], 'state': d['state']})
        elif self.path.startswith('/api/names'):
            dev, code, err = auth(self)
            if dev is None:
                self._send(code, err)
                return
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
        # ── привязка устройств: приглашение, вход по коду, запрос на привязку, ПИН ──
        if self.path.startswith('/api/pin'):
            body, err = self._json_body(64 * 1024)
            if err:
                self._send(400, {'ok': False, 'error': err})
                return
            ip = _client_ip(self)
            ok, perr, wait = pin_check(body.get('pin'), ip)
            if not ok:
                self._send(403, {'ok': False, 'error': perr, 'wait': wait})
                return
            seats = _seats_now()
            if 'player' not in body:
                # первый шаг: список имён, чтобы клиент показал выбор «кто вы»
                st = (load_shared_state().get('state') or {})
                names = list(st.get('names') or [])
                n = seats if isinstance(seats, int) else max(MIN_SEATS, min(len(names), MAX_SEATS))
                self._send(200, {'ok': True, 'names': names[:n], 'seats': n, 'host': st.get('host')})
                return
            pl = body.get('player')
            if pl is not None and (not isinstance(pl, int) or isinstance(pl, bool) or not (0 <= pl < MAX_SEATS)):
                self._send(400, {'ok': False, 'error': 'player — 0..7 или null (гость)'})
                return
            if isinstance(pl, int) and seats is not None and pl >= seats:
                self._send(400, {'ok': False, 'error': 'место %d не за столом (сейчас мест: %d)' % (pl, seats)})
                return
            dev, token = pin_login(pl, body.get('label') or '', th=_cookie_th(self))
            self._cookie(token)
            self._send(200, {'ok': True, 'player': dev.get('player'), 'label': dev.get('label') or '',
                             'id': dev.get('id'),
                             'is_host': dev.get('player') is not None and _host_of_state() == dev.get('player')})
            return
        if self.path.startswith('/api/invite/accept'):
            body, err = self._json_body(64 * 1024)
            if err:
                self._send(400, {'ok': False, 'error': err})
                return
            dev, token, err = accept_invite(body.get('code'), body.get('label') or '', th=_cookie_th(self))
            if err:
                self._send(404, {'ok': False, 'error': err})
                return
            self._cookie(token)
            self._send(200, {'ok': True, 'player': dev.get('player'), 'label': dev.get('label') or '',
                             'id': dev.get('id')})
            return
        if self.path.startswith('/api/claim'):
            body, err = self._json_body(64 * 1024)
            if err:
                self._send(400, {'ok': False, 'error': err})
                return
            pl = body.get('player')
            if not isinstance(pl, int) or isinstance(pl, bool) or not (0 <= pl < MAX_SEATS):
                self._send(400, {'ok': False, 'error': 'player — 0..7'})
                return
            dev, token = claim_device(pl, body.get('label') or '', th=_cookie_th(self))
            if token:
                self._cookie(token)
            self._send(200, {'ok': True, 'pending': True, 'player': dev.get('player'), 'id': dev.get('id')})
            return
        if self.path.startswith('/api/invite'):
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            pl = body.get('player')
            if pl is not None and (not isinstance(pl, int) or isinstance(pl, bool) or not (0 <= pl < MAX_SEATS)):
                self._send(400, {'ok': False, 'error': 'player — 0..7 или null (гость)'})
                return
            code_v, url = create_invite(pl, body.get('label') or '')
            self._send(200, {'ok': True, 'code': code_v, 'url': url, 'player': pl, 'ttl': INVITE_TTL})
            return
        if self.path.startswith('/api/swap'):
            # перестановка мест (заморозка не крайнего игрока): устройства меняют игрока вместе с местом
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            a, b = body.get('a'), body.get('b')
            if not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x < MAX_SEATS for x in (a, b)):
                self._send(400, {'ok': False, 'error': 'a и b — 0..7'})
                return
            if a == b:
                self._send(400, {'ok': False, 'error': 'a и b — разные места'})
                return
            # STATE_LOCK -> DEV_LOCK (обратного порядка вложенности в коде нет)
            with STATE_LOCK:
                cur = load_shared_state()
                cur_state = cur.get('state') or {}
                cur_host = cur_state.get('host')
                with DEV_LOCK:
                    d = _dev_load()
                    for x in d['devices']:
                        if x.get('player') == a:
                            x['player'] = b
                        elif x.get('player') == b:
                            x['player'] = a
                    for i in d['invites']:
                        if i.get('player') == a:
                            i['player'] = b
                        elif i.get('player') == b:
                            i['player'] = a
                    _dev_save(d)
                # ведущий «едет» со своим устройством: host привязан к устройству, а не к номеру места.
                # иначе swap с участием ведущего молча отнимал у него права (state.host остался бы на старом месте)
                new_host = cur_host
                if isinstance(cur_host, int) and not isinstance(cur_host, bool) and 0 <= cur_host < MAX_SEATS:
                    if cur_host == a:
                        new_host = b
                    elif cur_host == b:
                        new_host = a
                if new_host != cur_host:
                    cur_state = dict(cur_state)
                    cur_state['host'] = new_host
                    cur['rev'] += 1
                    cur['state'] = cur_state
                    save_shared_state(cur)
            self._send(200, {'ok': True, 'devices': public_devices(), 'host': new_host})
            return
        if self.path.startswith('/api/devices/reassign'):
            # вернуть игрока из заморозки не по очереди: устройства переезжают на его новое место
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            ids = body.get('ids') or []
            pl = body.get('player')
            if not isinstance(ids, list) or not isinstance(pl, int) or isinstance(pl, bool) or not (0 <= pl < MAX_SEATS):
                self._send(400, {'ok': False, 'error': 'нужны ids (список) и player 0..7'})
                return
            ids = [str(x) for x in ids]
            with DEV_LOCK:
                d = _dev_load()
                n = 0
                for x in d['devices']:
                    if x.get('id') in ids:
                        x['player'] = pl
                        x['status'] = 'active'
                        n += 1
                # чужое устройство на этом же слоте (другой замороженный игрок после swap) — за пределы стола
                if n:
                    for x in d['devices']:
                        if x.get('id') not in ids and x.get('player') == pl:
                            x['player'] = -1
                    _dev_save(d)
            self._send(200, {'ok': True, 'moved': n, 'devices': public_devices()})
            return
        if self.path.startswith('/api/devices/approve'):
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            did = str(body.get('id') or '')
            with DEV_LOCK:
                d = _dev_load()
                found = next((x for x in d['devices'] if x.get('id') == did), None)
                if not found:
                    self._send(404, {'ok': False, 'error': 'устройство не найдено'})
                    return
                found['status'] = 'active'
                _dev_save(d)
            self._send(200, {'ok': True, 'devices': public_devices()})
            return
        if self.path.startswith('/api/devices/revoke'):
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            did = str(body.get('id') or '')
            pl = body.get('player')
            if did:
                with DEV_LOCK:
                    d = _dev_load()
                    before = len(d['devices'])
                    d['devices'] = [x for x in d['devices'] if x.get('id') != did]
                    if len(d['devices']) == before:
                        self._send(404, {'ok': False, 'error': 'устройство не найдено'})
                        return
                    _dev_save(d)
            elif isinstance(pl, int) and not isinstance(pl, bool):
                # «Заморозить игрока»: снимаем все устройства этого места
                with DEV_LOCK:
                    d = _dev_load()
                    d['devices'] = [x for x in d['devices'] if x.get('player') != pl]
                    _dev_save(d)
            else:
                self._send(400, {'ok': False, 'error': 'нужен id устройства или player'})
                return
            self._send(200, {'ok': True, 'devices': public_devices()})
            return
        if self.path.startswith('/api/deal/edit'):
            dev, code, err = auth(self, allow_guest=False)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            code, resp = deal_edit_post(body, dev)
            self._send(code, resp)
            return
        if self.path.startswith('/api/deal/close'):
            dev, code, err = auth(self, allow_guest=False)
            if dev is None:
                self._send(code, err)
                return
            self._json_body(16 * 1024)
            code, resp = deal_close_post(dev)
            self._send(code, resp)
            return
        if self.path.startswith('/api/state'):
            dev, code, err = auth(self, allow_guest=False)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(1024 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            code, resp = shared_state_post(body, dev)
            self._send(code, resp)
            return
        if self.path.startswith('/api/tg-send'):
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > 256 * 1024:
                self._send(400, {'ok': False, 'error': 'плохое тело'})
                return
            try:
                body = json.loads(self.rfile.read(n).decode('utf-8'))
                chat_id = str(body.get('chat_id') or '').strip()
                text = str(body.get('text') or '').strip()
                card = body.get('card') if isinstance(body.get('card'), dict) else None
                fallback = str(body.get('fallback') or '').strip()
                if not chat_id.lstrip('-').isdigit() or (not text and not card):
                    raise ValueError('нужен chat_id (число) и текст')
                tok = _tg_token()
                if not tok:
                    raise ValueError('нет токена бота')
                photo_ok = False
                if card:
                    try:
                        png = render_series_card(card)
                        photo_ok = _tg_send_photo(tok, chat_id, png, text[:1024])
                    except Exception as e:
                        sys.stderr.write('tg card failed: %s\n' % e)
                if photo_ok:
                    self._send(200, {'ok': True, 'photo': True})
                    return
                fb = fallback or text
                if not fb:
                    raise ValueError('текст не передан, а картинка не ушла')
                data = urllib.parse.urlencode({'chat_id': chat_id, 'text': fb[:4000]}).encode()
                req = urllib.request.Request('https://api.telegram.org/bot%s/sendMessage' % tok, data=data)
                with urllib.request.urlopen(req, timeout=20) as r:
                    resp = json.loads(r.read().decode('utf-8'))
                if not resp.get('ok'):
                    raise ValueError(resp.get('description') or 'telegram error')
                self._send(200, {'ok': True, 'photo': False})
            except Exception as e:
                self._send(502, {'ok': False, 'error': str(e)[:300]})
            return
        if self.path.startswith('/api/alice-say'):
            # ручная озвучка (проверка/кнопка): только ведущий
            dev, code, err = auth(self, need_host=True)
            if dev is None:
                self._send(code, err)
                return
            body, e = self._json_body(16 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            ok, aerr = alice_say(str(body.get('text') or ''))
            self._send(200, {'ok': True, 'spoke': ok, 'error': aerr or None, 'entity': ALICE_ENTITY})
            return
        if self.path.startswith('/api/names'):
            dev, dcode, derr = auth(self, need_host=True)
            if dev is None:
                self._send(dcode, derr)
                return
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
        if self.path.startswith('/api/recognize/again'):
            dev, rcode, rerr = auth(self, allow_guest=False)
            if dev is None:
                self._send(rcode, rerr)
                return
            body, e = self._json_body(64 * 1024)
            if e:
                self._send(400, {'ok': False, 'error': e})
                return
            who = dev.get('player')
            if not isinstance(who, int) or isinstance(who, bool) or not (0 <= who < MAX_SEATS):
                self._send(403, {'ok': False, 'error': 'гость — только просмотр'})
                return
            slot = body.get('slot') if isinstance(body, dict) else None
            if slot is not None and (not isinstance(slot, int) or isinstance(slot, bool)
                                     or not (0 <= slot < MAX_SEATS)):
                self._send(400, {'ok': False, 'error': 'slot — 0..7 или null (последнее фото устройства)'})
                return
            tk = body.get('taken')
            taken2 = parse_taken(','.join(tk)) if isinstance(tk, list) else None
            job2 = str(body.get('job') or '')[:64]
            if job2:
                # Асинхронно (см. /api/recognize): долгий POST обрывает KeenDNS-прокси.
                _job_set(job2, try_=0, max_=5, stage='перечитываю фото', problems=None,
                         seconds=0.0, done=False)
                threading.Thread(target=_recognize_again_job_run, daemon=True,
                                 args=(job2, slot, taken2, dev, who)).start()
                self._send(202, {'ok': True, 'pending': True, 'job': job2})
                return
            try:
                code, res = recognize_again_post(slot, taken2, progress=None,
                                                 dev_id=dev.get('id'))
            except Exception as e:
                log_event({'event': 'again_error', 'slot': slot, 'error': '%s: %s' % (type(e).__name__, e)})
                self._send(500, {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)})
                return
            try:
                rec = (LAST_PHOTOS.get('p:%d' % slot) if isinstance(slot, int) and not isinstance(slot, bool)
                       else LAST_PHOTOS.get('d:%s' % dev.get('id'))) or {}
                if rec.get('raw') and code == 200:
                    _save_problem_photo(rec['raw'], res, 'again', rec.get('alt'))
            except Exception:
                pass
            log_event({'event': 'recognize_again', 'slot': slot, 'by': who, 'code': code,
                       'path': res.get('path'), 'tries': res.get('tries'),
                       'warnings': res.get('warnings') or [], 'seconds': res.get('seconds'),
                       'cost': res.get('cost')})
            self._send(code, res)
            return
        if self.path.startswith('/api/recognize/alt'):
            # Второй кадр серии: клиент присылает его перед основным фото; сервер хранит
            # его и читает при эскалации (одноразово, TTL 90 с) — другой кадр вместо повтора.
            dev, rcode, rerr = auth(self, allow_guest=False)
            if dev is None:
                self._send(rcode, rerr)
                return
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > MAX_BODY:
                self._send(413, {'ok': False, 'error': 'пустое или слишком большое фото (%d байт)' % n})
                return
            raw = self.rfile.read(n)
            if dev.get('id'):
                LAST_ALT['d:%s' % dev['id']] = {'raw': raw, 'ts': time.time()}
            self._send(200, {'ok': True, 'bytes': len(raw)})
            return
        if self.path.startswith('/api/exp'):
            dev, rcode, rerr = auth(self, allow_guest=False)
            if dev is None:
                self._send(rcode, rerr)
                return
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > MAX_BODY:
                self._send(413, {'ok': False, 'error': 'пустое или слишком большое фото (%d байт)' % n})
                return
            raw = self.rfile.read(n)
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            jid = (q.get('job') or [''])[0][:64] or ('x' + secrets.token_hex(4))
            _exp_set(jid, done=False, step='отправка фото', results=[], total=0, done_n=0)
            threading.Thread(target=_exp_job_run, daemon=True, args=(jid, raw)).start()
            self._send(202, {'ok': True, 'pending': True, 'job': jid})
            return
        if not self.path.startswith('/api/recognize'):
            self._send(404, {'ok': False, 'error': 'not found'})
            return
        dev, rcode, rerr = auth(self, allow_guest=False)
        if dev is None:
            self._send(rcode, rerr)
            return
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > MAX_BODY:
            self._send(413, {'ok': False, 'error': 'пустое или слишком большое фото (%d байт)' % n})
            return
        raw = self.rfile.read(n)
        t0 = time.time()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        job = (q.get('job') or [''])[0][:64]
        try:
            taken = parse_taken((q.get('taken') or [''])[0])

            alt = None
            ka = 'd:%s' % dev.get('id') if dev.get('id') else None
            if ka:
                # клиент шлёт второй кадр параллельно с основным и ставит alt=1:
                # ждём его чуть-чуть (обычно он приходит раньше основного фото)
                if (q.get('alt') or [''])[0] == '1':
                    waited = 0.0
                    while ka not in LAST_ALT and waited < 2.0:
                        time.sleep(0.05); waited += 0.05
                if ka in LAST_ALT:
                    a = LAST_ALT.pop(ka)
                    if time.time() - a.get('ts', 0) <= LAST_ALT_TTL:
                        alt = a.get('raw')
            if job:
                # Асинхронно: долгий POST обрывает KeenDNS-прокси (отдаёт HTML вместо
                # JSON → «Unexpected token '<'»). Фото приняли, задача пошла; ход и
                # результат — через /api/recognize/progress (job.result).
                _job_set(job, try_=0, max_=5, stage='отправка фото', problems=None,
                         seconds=0.0, done=False,
                         steps=_ladder_steps(_escalation_ladder(alt is not None)),
                         verify=CONSENSUS_TITLE)
                threading.Thread(target=_recognize_job_run, daemon=True,
                                 args=(job, raw, taken, alt, dev, t0,
                                       self.client_address[0])).start()
                self._send(202, {'ok': True, 'pending': True, 'job': job})
                return
            res = recognize(raw, taken=taken, progress=None, alt_jpeg=alt)
        except Exception as e:
            log_event({'event': 'error', 'ip': self.client_address[0], 'bytes': len(raw),
                       'error': '%s: %s' % (type(e).__name__, e), 'wall': round(time.time() - t0, 1)})
            if job:
                _job_set(job, done=True, error='%s: %s' % (type(e).__name__, e), seconds=round(time.time() - t0, 1))
            self._send(500, {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)})
            return
        # Запоминаем фото: по месту (кто снимал) и по устройству — при дублях перечитаем
        # его без новой съёмки.
        slot = dev.get('player')
        if res.get('ok'):
            item = {'raw': raw, 'alt': alt, 'taken': list(taken or []), 'ts': time.time(),
                    'slot': slot if isinstance(slot, int) and not isinstance(slot, bool) else None}
            if item['slot'] is not None:
                LAST_PHOTOS['p:%d' % item['slot']] = item
            if dev.get('id'):
                LAST_PHOTOS['d:%s' % dev['id']] = item
            save_deal_photo(raw, item['slot'], res)
        log_event({'event': 'recognize', 'ip': self.client_address[0], 'bytes': len(raw),
                   'path': res.get('path'), 'tries': res.get('tries'), 'escalated': res.get('escalated'),
                   'players': len(res.get('players') or []),
                   'positions': [p.get('position') for p in (res.get('players') or [])],
                   'taken': len(taken),
                   'warnings': res.get('warnings') or [],
                   'seconds': res.get('seconds'), 'cost': res.get('cost'),
                   'wall': round(time.time() - t0, 1), **_recog_trace(res)})
        if job:
            _job_set(job, done=True, seconds=res.get('seconds'), path=res.get('path'),
                     tries=res.get('tries'), stage='готово', problems=0)
        self._send(200, res)

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (time.strftime('%H:%M:%S'), fmt % args))


def cli(argv):
    """CLI без запуска сервера: ofc-recognizer invite [--player N|guest] [--label ТЕКСТ] | devices"""
    cmd = argv[1]
    if cmd == 'devices':
        for x in public_devices():
            print('%-8s player=%-5s %-8s %s  %s' % (x['id'], x['player'], x['status'], x['label'],
                                                   time.strftime('%d.%m %H:%M', time.localtime(x['last']))))
        return 0
    if cmd == 'pin':
        if len(argv) < 3 or not re.fullmatch(r'\d{4,12}', argv[2] or ''):
            sys.stderr.write('ПИН: 4..12 цифр, например: pin 1313\n')
            return 2
        set_pin(argv[2])
        print(json.dumps({'ok': True, 'pin_set': True}, ensure_ascii=False))
        return 0
    if cmd == 'invite':
        player, label, i = 0, '', 2
        while i < len(argv):
            if argv[i] == '--player' and i + 1 < len(argv):
                v = argv[i + 1]
                player = None if v in ('guest', 'гость', 'гость') else int(v)
                i += 2
            elif argv[i] == '--label' and i + 1 < len(argv):
                label = argv[i + 1]
                i += 2
            else:
                sys.stderr.write('неизвестный аргумент: %s\n' % argv[i])
                return 2
        if player is not None and not (0 <= player < MAX_SEATS):
            sys.stderr.write('player — 0..7 или guest\n')
            return 2
        code, url = create_invite(player, label)
        print(json.dumps({'ok': True, 'player': player, 'code': code, 'url': url, 'ttl': INVITE_TTL}, ensure_ascii=False))
        return 0
    sys.stderr.write('неизвестная команда: %s\n' % cmd)
    return 2


def main():
    if len(sys.argv) > 1 and not sys.argv[1].isdigit():
        sys.exit(cli(sys.argv))
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8101
    srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    print('ofc-recognizer listening on 127.0.0.1:%d (model %s)' % (port, MODEL), flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()