#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тесты фото раскладов для спорных ситуаций (кольцо ofc-last-photos + /api/deal-photo*).
Запуск: python3 tests/test_photos.py  (stdlib, без сети)"""
import hashlib, importlib.util, json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

SDIR = tempfile.mkdtemp(prefix='ofc-photo-test-')
os.environ['OFC_STATE_DIR'] = SDIR
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('ofcserver', os.path.join(ROOT, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

fails = []


def check(name, ok, detail=None):
    print(('PASS ' if ok else 'FAIL ') + name, '' if ok else detail)
    if not ok:
        fails.append(name)


# ── функции сохранения/поиска ──
res = {'ok': True, 'players': [{'position': 'bottom', 'top': ['6s', '3h', 'Kh'],
                                'mid': ['3c', '5s', 'Qh', 'Qd', 'Ks'],
                                'bot': ['3d', '4h', '5d', '7s', '7h']}],
       'warnings': [], 'seconds': 8.2}
t0 = time.time()
f1 = srv.save_deal_photo(b'JPEG-1', 0, res)
f2 = srv.save_deal_photo(b'JPEG-2', 1, res)
check('файл сохранён', bool(f1) and os.path.exists(os.path.join(srv.PIC_DIR, f1)))
idx = srv._pic_index()
check('index.json ведётся', len(idx) == 2 and idx[0].get('slot') == 0, idx)
check('карты в метаданных', idx[0].get('cards') == ['6s', '3h', 'Kh', '3c', '5s', 'Qh', 'Qd', 'Ks', '3d', '4h', '5d', '7s', '7h'],
      idx[0].get('cards'))
found = srv.find_deal_photos(t0 - 5, time.time() + 5)
check('поиск по окну находит два места', [p['slot'] for p in found] == [0, 1], found)
check('поиск вне окна пуст', srv.find_deal_photos(t0 + 100, t0 + 200) == [])
check('фото по id отдаётся', srv.deal_photo_bytes(f1) == b'JPEG-1')
check('чужое имя отклонено', srv.deal_photo_bytes('../ofc-state.json') is None)
check('несуществующее имя отклонено', srv.deal_photo_bytes('nope.jpg') is None)

# перезапись: последнее фото слота в окне — выбирается более новое
time.sleep(0.01)
f3 = srv.save_deal_photo(b'JPEG-3', 0, res)
found = srv.find_deal_photos(t0 - 5, time.time() + 5)
check('на слот берётся последнее фото', [p['file'] for p in found if p['slot'] == 0] == [f3], found)

# ротация по количеству
old_max = srv.PIC_MAX
srv.PIC_MAX = 3
for i in range(4):
    srv.save_deal_photo(b'JPEG-x%d' % i, 2, res)
srv.PIC_MAX = old_max
idx = srv._pic_index()
files = [x for x in os.listdir(srv.PIC_DIR) if x.endswith('.jpg')]
check('ротация: осталось 3 последних', len(idx) == 3 and len(files) == 3, (len(idx), len(files)))
check('ротация: старые файлы удалены', f1 not in files and f2 not in files, files)
check('пустое фото не сохраняется', srv.save_deal_photo(b'', 0, res) is None)

# ротация по возрасту
srv.PIC_TTL = 0.001
time.sleep(0.02)
srv.save_deal_photo(b'JPEG-new', 3, res)
idx = srv._pic_index()
check('ротация по возрасту: старые ушли', len(idx) == 1 and idx[0]['slot'] == 3, idx)
srv.PIC_TTL = 14 * 86400

# ── HTTP-стенд ──
PORT = 8261
BASE = 'http://127.0.0.1:%d' % PORT


def th(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


blank = {'top': [], 'mid': [], 'bot': []}
state = {'seats': 4, 'host': 0, 'names': ['A', 'B', 'C', 'D'],
         'profiles': [{'photo': '', 'tg': ''} for _ in range(4)],
         'cur': {'hands': [dict(blank) for _ in range(4)], 'active': 0, 'line': 'top',
                 'fixes': [], 'disputed': 0, 'dealId': 0, 'dealClosed': False},
         'deals': [], 'closed': [], 'bench': [], 'startedAt': None, 'tgChat': '',
         'fiftyAlerted': False, 'game': 'ofc', 'roster': []}
with open(os.path.join(SDIR, 'ofc-state.json'), 'w') as f:
    json.dump({'rev': 1, 'state': state}, f)
with open(os.path.join(SDIR, 'ofc-devices.json'), 'w') as f:
    json.dump({'devices': [{'id': 'dev0', 'th': th('tok0'), 'player': 0, 'label': 'host',
                            'status': 'active', 'created': 1, 'last': 1}],
               'invites': [], 'pin_sha': ''}, f)
proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'recognizer', 'server.py'), str(PORT)],
                        env={**os.environ, 'OFC_STATE_DIR': SDIR},
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def get(path, tok=None):
    h = {'Cookie': 'ofc_sess=' + tok} if tok else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE + path, headers=h), timeout=10) as r:
            return r.status, r.headers.get('Content-Type', ''), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get('Content-Type', ''), e.read()


try:
    for _ in range(50):
        try:
            get('/api/health')
            break
        except Exception:
            time.sleep(0.2)
    code, _, body = get('/api/deal-photos?from=0&to=9999999999')
    check('без cookie — 401', code == 401, code)
    code, _, body = get('/api/deal-photos?from=0&to=9999999999', 'tok0')
    j = json.loads(body)
    check('/api/deal-photos отдаёт список', code == 200 and j.get('ok') and len(j.get('photos') or []) == 1, j)
    code, ct, body = get('/api/deal-photo?id=' + j['photos'][0]['file'], 'tok0')
    check('/api/deal-photo отдаёт jpeg', code == 200 and ct.startswith('image/jpeg') and body.startswith(b'JPEG'), (code, ct))
    code, ct, body = get('/api/deal-photo?id=nope.jpg', 'tok0')
    check('/api/deal-photo: нет файла → 404', code == 404, code)
finally:
    proc.terminate()
    proc.wait(timeout=5)

print('\n' + ('OK — провалов нет' if not fails else 'ПРОВАЛЫ: ' + ', '.join(fails)))
sys.exit(1 if fails else 0)
