#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тест стенда экспериментов (/api/exp, /api/exp/progress): HTTP-путь и задание-джоб.
Сеть не нужна — модели подменены. Запуск: python3 tests/test_exp.py"""
import hashlib, importlib.util, io, json, os, sys, tempfile, threading, time, urllib.request, urllib.error

SDIR = tempfile.mkdtemp(prefix='ofc-exp-test-')
EDIR = tempfile.mkdtemp(prefix='ofc-exp-photos-')
os.environ['OFC_STATE_DIR'] = SDIR
os.environ['OFC_EXP_DIR'] = EDIR
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('ofcserver', os.path.join(ROOT, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

from PIL import Image  # noqa: E402

PORT = 8198
BASE = 'http://127.0.0.1:%d' % PORT


def th(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


devices = {'devices': [
    {'id': 'dev0', 'th': th('tok0'), 'player': 0, 'label': 'host', 'status': 'active', 'created': 1, 'last': 1},
], 'invites': []}
with open(os.path.join(SDIR, 'ofc-devices.json'), 'w') as f:
    json.dump(devices, f)

RES = [{'position': 'bottom', 'top': ['Ah', 'Kh', 'Qh'], 'mid': ['2c', '3c', '4c', '5c', '6c'],
        'bot': ['7d', '8d', '9d', '10d', 'Jd']}]


def fake_wp(im, temperature=0, taken=None, model=None, timeout=240):
    return [{'position': 'bottom',
             'lines': {'top': RES[0]['top'], 'mid': RES[0]['mid'], 'bot': RES[0]['bot']},
             'cards': [(c, 100.0, 100.0) for c in RES[0]['top'] + RES[0]['mid'] + RES[0]['bot']],
             'bbox': [0, 0, 1000, 1000]}], 0.01


srv._whole_players = fake_wp
srv._consensus_round = lambda im, taken=None, temperature=0, budget=None, models=None: (
    RES, 0.02, [], [], {'unsure_count': 0, 'models': ['a', 'b']})
srv._recognize_crops = lambda im, taken=None, temperature=0, deadline=None: (RES, 0.03, [])
srv.recognize = lambda raw, taken=None, progress=None, alt_jpeg=None: (
    {'ok': True, 'players': RES, 'cost': 0.04, 'warnings': []})

httpd = srv.ThreadingHTTPServer(('127.0.0.1', PORT), srv.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()

fails = []


def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' | ' + str(extra)) if extra and not cond else ''))
    if not cond:
        fails.append(name)


def req(method, path, tok=None, body=None, jpeg=None):
    h = {}
    if tok:
        h['Cookie'] = 'ofc_sess=' + tok
    data = None
    if jpeg is not None:
        data = jpeg
        h['Content-Type'] = 'image/jpeg'
    elif body is not None:
        data = json.dumps(body).encode()
        h['Content-Type'] = 'application/json'
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


buf = io.BytesIO()
Image.new('RGB', (64, 48), (30, 90, 60)).save(buf, format='JPEG')
jpg = buf.getvalue()

code, d = req('POST', '/api/exp?job=t0', jpeg=jpg)
check('E1 без cookie -> 401', code == 401, (code, d))

code, d = req('POST', '/api/exp?job=t1', tok='tok0', jpeg=jpg)
check('E2 POST /api/exp -> 202 pending с job', code == 202 and d.get('pending') and d.get('job') == 't1', (code, d))

job = None
for _ in range(80):
    code, d = req('GET', '/api/exp/progress?job=t1', tok='tok0')
    job = d.get('job') or {}
    if job.get('done'):
        break
    time.sleep(0.1)

check('E3 джоб дошёл до done', bool(job and job.get('done')), job)
rows = (job or {}).get('results') or []
check('E4 в результатах 9 строк с именами и временем',
      len(rows) == 9 and all(('name' in r and ('sec' in r)) for r in rows), [r.get('name') for r in rows])
check('E5 у строк есть расклад (13 карт) и проблема 0',
      rows and len(rows[0].get('cards') or []) == 13 and rows[0].get('score') == 0, rows[:1])
fname = (job or {}).get('file') or ''
check('E6 фото сохранено в EXP_DIR', bool(fname) and os.path.exists(os.path.join(EDIR, fname)), fname)

code, d = req('GET', '/api/exp/progress?job=nope', tok='tok0')
check('E7 неизвестный job -> unknown, не 500', code == 200 and (d.get('job') or {}).get('unknown'), (code, d))

httpd.shutdown()
print('── ИТОГО: %d провалов' % len(fails))
sys.exit(1 if fails else 0)
