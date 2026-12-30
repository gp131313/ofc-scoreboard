#!/usr/bin/env python3
# Стенд эскалации распознавания (recognizer/server.py, ofc-v97):
#   лестница whole -> whole(t) -> whole(MODEL_ALT) -> crops -> crops(t) до положительного результата,
#   оповещение о ходе эскалации (progress), /api/recognize/progress, /api/recognize/again.
# Внешние вызовы (ask/_verify_suits) замоканы — сеть не используется.
# Запуск: python3 tests/test_escalation.py
import hashlib, importlib.util, io, json, os, shutil, sys, tempfile, threading, time, urllib.request, urllib.error

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDIR = tempfile.mkdtemp(prefix='ofc-escal-')
os.environ['OFC_STATE_DIR'] = SDIR
PORT = 8199
BASE = 'http://127.0.0.1:%d' % PORT

spec = importlib.util.spec_from_file_location('ofcserver', os.path.join(REPO, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

from PIL import Image

def jpeg(w=400, h=300, color=(120, 130, 140)):
    b = io.BytesIO()
    Image.new('RGB', (w, h), color).save(b, 'JPEG')
    return b.getvalue()

RANKS = '23456789TJQKA'; SUITS = 'shdc'
DECK = [r + s for s in SUITS for r in RANKS]

def ph(offset=0, bad_card=None):
    """Расклад из 13 карт со сдвигом offset по колоде; bad_card — подменить последнюю карту."""
    c = DECK[offset:offset + 13]
    if bad_card:
        c = c[:12] + [bad_card]
    return {'position': 'bottom', 'top': c[:3], 'mid': c[3:8], 'bot': c[8:13], 'bbox': [10, 10, 900, 900]}

def as_result(*players):
    """Результат в формате recognize['players'] (плоские top/mid/bot)."""
    return [{'position': p['position'], 'top': p['top'], 'mid': p['mid'], 'bot': p['bot'], 'bbox': p['bbox']}
            for p in players]

def whole_of(*players):
    """Псевдо-результат _whole_players: список dict с lines."""
    out = []
    for p in players:
        out.append({'position': p['position'], 'lines': {'top': p['top'], 'mid': p['mid'], 'bot': p['bot']},
                    'cards': [(c, 1.0, 1.0) for c in p['top'] + p['mid'] + p['bot']], 'bbox': p['bbox']})
    return out

fails = []
def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' | ' + str(extra)) if extra and not cond else ''))
    if not cond:
        fails.append(name)

# ── моки внешних вызовов (ofc-v106: первая ступень — консилиум из трёх моделей) ──
srv.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError('ask не должен вызываться'))

def run(whole_answers, cons_answers, crops_answer, taken=None, alt=None):
    """whole_answers — ответы _whole_players (1-я ступень, список раскладов ph или [] → пусто),
    cons_answers — ответы _consensus_round (2-я ступень) по очереди,
    crops_answer — (result, cost, warnings); alt — второй кадр серии (байты JPEG)."""
    calls = []
    imgs = []
    wa = list(whole_answers)
    ca = list(cons_answers)

    def fake_whole(im, temperature=0, taken=None, model=None, timeout=240):
        calls.append(('whole', temperature))
        imgs.append(im)
        a = wa.pop(0) if wa else []
        if not a:
            return [], 0.01
        return whole_of(*a), 0.01

    def fake_cons(im, taken=None, temperature=0, budget=None):
        calls.append(('consensus', temperature))
        imgs.append(im)
        a = ca.pop(0) if ca else None
        if a is None:
            return [], 0.01, [], [], {'models': []}
        return a, 0.01, [], [], {'models': ['consensus'], 'votes': {}}

    def fake_crops(im, taken=None, temperature=0, deadline=None):
        calls.append(('crops', temperature))
        return crops_answer

    orig_w, orig_c, orig_cr, orig_v, orig_f = (srv._whole_players, srv._consensus_round,
                                               srv._recognize_crops, srv._verify_suits, srv._farm_players)
    srv._whole_players, srv._consensus_round, srv._recognize_crops = fake_whole, fake_cons, fake_crops
    srv._verify_suits = lambda im, pls, result, deck_limit, taken=None, farm=None, deadline=None: (result, 0.01, [], [])
    srv._farm_players = lambda im, taken=None, timeout=None: (_ for _ in ()).throw(RuntimeError('нет фермы'))
    prog = []
    try:
        res = srv.recognize(jpeg(), taken=taken, progress=prog.append, alt_jpeg=alt)
    finally:
        (srv._whole_players, srv._consensus_round, srv._recognize_crops,
         srv._verify_suits, srv._farm_players) = orig_w, orig_c, orig_cr, orig_v, orig_f
    run.imgs = imgs
    return res, prog, calls

# T1: первая ступень (одна Gemini Flash на всё фото) чистая -> сразу готово, без эскалации
good = as_result(ph(0))
res, prog, calls = run([[ph(0)]], [good], ([], 0.0, []))
check('T1 чистая первая ступень: tries=1, escalated=False, path whole',
      res.get('tries') == 1 and res.get('escalated') is False and res.get('path') == 'whole', res)
check('T1b одна ступень, прогресс: 1 стадия', len(calls) == 1 and len(prog) >= 1, (calls, prog))
check('T1c в ответе след лестницы: first_model/model/models/attempts = Gemini Flash latest',
      res.get('first_model') == srv.MODEL_TITLES.get(srv.MODEL)
      and res.get('model') == srv.MODEL_TITLES.get(srv.MODEL)
      and res.get('models') == [srv.MODEL_TITLES.get(srv.MODEL)]
      and [a.get('result') for a in (res.get('attempts') or [])] == ['ok']
      and res.get('verify_model') == srv.MODEL_TITLES.get(srv.MODEL_VERIFY), res)
check('T1d шаги прогресса: 4 ступени, первая — whole (одна модель), вторая — консилиум',
      len(prog[-1].get('steps') or []) == 4
      and prog[-1]['steps'][0]['model'] == srv.MODEL_TITLES.get(srv.MODEL)
      and prog[-1]['steps'][1]['model'] == srv.CONSENSUS_TITLE
      and prog[-1].get('verify') == srv.MODEL_TITLES.get(srv.MODEL_VERIFY), prog[-1].get('steps'))

# T2: дубль на первой ступени -> консилиум (t=0.35) -> кропы (pro), там чисто
dup1 = as_result(ph(0), ph(13, bad_card=DECK[0]))   # вторая рука тоже с 2s -> дубль
res, prog, calls = run([[ph(0), ph(13, bad_card=DECK[0])]], [dup1], (as_result(ph(0), ph(13)), 0.5, []))
check('T2 дубль -> эскалация до кропов: tries=3, escalated=True, path crops',
      res.get('tries') == 3 and res.get('escalated') is True and res.get('path') == 'crops', res)
check('T2b ступени: whole t0 -> consensus t0.35 -> crops t0',
      calls == [('whole', 0.0), ('consensus', 0.35), ('crops', 0.0)], calls)
check('T2c прогресс сообщает о проблемах и о попытках',
      any(p.get('problems') for p in prog) and prog[-1].get('try') == 3, prog)
check('T2d в ответе нет проблем в руках', srv._problem_score(res['players'], 1, None) == 0, res['players'])
check('T2e след лестницы: 2 ступени с проблемами, ответили кропы',
      [a.get('result') for a in res['attempts']] == ['problems', 'problems', 'ok']
      and res['model'] == srv.MODEL_TITLES.get(srv.MODEL_PRO)
      and res['models'] == [srv.MODEL_TITLES.get(srv.MODEL), srv.CONSENSUS_TITLE,
                            srv.MODEL_TITLES.get(srv.MODEL_PRO)],
      res.get('attempts'))

# T3: все ступени с проблемами -> вернуть лучшее + предупреждение, tries=4
res, prog, calls = run([[ph(0), ph(13, bad_card=DECK[0])]], [dup1, dup1],
                       (as_result(ph(0), ph(13, bad_card=DECK[0])), 0.5, ['дубль']))
check('T3 лестница исчерпана: tries=4, escalated=True',
      res.get('tries') == 4 and res.get('escalated') is True, res)
check('T3b в warnings есть предупреждение об эскалации',
      any('эскалация не дала чистого результата' in w for w in (res.get('warnings') or [])), res.get('warnings'))
check('T3c ступени: whole + consensus + 2 crops', len(calls) == 4 and calls[1][0] == 'consensus'
      and calls[-1][0] == 'crops' and calls[-1][1] == 0.4, calls)
check('T3d в attempts 4 записи, последняя — кропы с проблемами',
      len(res['attempts']) == 4 and res['attempts'][-1].get('mode') == 'crops'
      and res['attempts'][-1].get('result') == 'problems' and (res['attempts'][-1].get('problems') or 0) > 0,
      res.get('attempts'))

# T4: первая ступень ничего не нашла -> эскалация доходит до crops и там чистая рука
res, prog, calls = run([[]], [[]], (as_result(ph(0)), 0.5, []))
check('T4 пустое первое чтение -> crops чистая: tries=3, path crops',
      res.get('tries') == 3 and res.get('path') == 'crops' and not srv._issues(res['players'], 1, None), res)
check('T4b прогресс: 3 шага', prog[-1].get('try') == 3, prog)

# T5: дубль в одной руке (2 одинаковые карты) — сразу проблема
onehand_dup = {'position': 'bottom', 'top': ['2s', '2s', '3s'], 'mid': DECK[3:8], 'bot': DECK[8:13], 'bbox': [0, 0, 1, 1]}
check('T5 дубль внутри руки даёт проблему', srv._problem_score([onehand_dup], 1, None) == 1)
check('T5b дубль с taken даёт проблему', srv._problem_score([ph(0)], 1, [DECK[0]]) == 1)
check('T5c чистая рука — 0 проблем', srv._problem_score([ph(0)], 1, []) == 0)
short = dict(ph(0)); short['bot'] = short['bot'][:4]
check('T5d неполный расклад — проблема', srv._problem_score([short], 1, None) >= 13)
check('T5h неподтверждённая масть — проблема для эскалации',
      srv._problem_score([ph(0)], 1, None, 1) == 1
      and srv._problem_score([ph(0)], 1, None, 0) == 0)

# T5i: консилиум дал все 13 карт, но одну масть не подтвердил (unsure_count) — это проблема,
# лестница продолжается до кропов (жалоба 29.12: «эскалация не произошла, масть неверная»)
calls_u = []
def whole_dup(im, temperature=0, taken=None, model=None, timeout=240):
    calls_u.append(('whole', temperature))
    return whole_of(ph(0), ph(13, bad_card=DECK[0])), 0.01
def cons_unsure(im, taken=None, temperature=0, budget=None):
    calls_u.append(('consensus', temperature))
    return as_result(ph(0)), 0.01, ['bottom: масть не подтверждена: Qs/Qh'], [], \
        {'models': ['consensus'], 'votes': {}, 'unsure_count': 1}
def crops_ok(im, taken=None, temperature=0, deadline=None):
    calls_u.append(('crops', temperature))
    return as_result(ph(0)), 0.5, []
orig_w, orig_c, orig_cr, orig_v, orig_f = (srv._whole_players, srv._consensus_round,
                                           srv._recognize_crops, srv._verify_suits, srv._farm_players)
srv._whole_players, srv._consensus_round, srv._recognize_crops = whole_dup, cons_unsure, crops_ok
srv._verify_suits = lambda im, pls, result, deck_limit, taken=None, farm=None, deadline=None: (result, 0.01, [], [])
srv._farm_players = lambda im, taken=None, timeout=None: (_ for _ in ()).throw(RuntimeError('нет фермы'))
try:
    res_u = srv.recognize(jpeg(), taken=None, progress=None, alt_jpeg=None)
finally:
    srv._whole_players, srv._consensus_round, srv._recognize_crops, srv._verify_suits, srv._farm_players = \
        orig_w, orig_c, orig_cr, orig_v, orig_f
check('T5i неподтверждённая масть на консилиуме -> эскалация до кропов', len(calls_u) == 3
      and calls_u[-1][0] == 'crops' and res_u.get('tries') == 3
      and [a.get('result') for a in (res_u.get('attempts') or [])] == ['problems', 'problems', 'ok'],
      (calls_u, res_u.get('attempts')))

# T6: дедлайн по времени — после первой ступени эскалация не продолжается
srv.ESC_DEADLINE = 0
res, prog, calls = run([[ph(0), ph(13, bad_card=DECK[0])]], [dup1, dup1],
                       (as_result(ph(0), ph(13, bad_card=DECK[0])), 0.5, []))
check('T0 дедлайн: 1 ступень и остановка по времени',
      len(calls) == 1 and any('остановлена по времени' in w for w in (res.get('warnings') or [])), (calls, res))
srv.ESC_DEADLINE = 30

# T0b: таймаут первой ступени не больше дедлайна (30 с), то же для бюджета консилиума
_seen_tmo = []


def _w_chk(im, temperature=0, taken=None, model=None, timeout=240):
    _seen_tmo.append(timeout)
    raise RuntimeError('стоп-тест')


saved_w0 = (srv._whole_players, srv._consensus_round, srv._recognize_crops, srv._verify_suits)
srv._whole_players = _w_chk
srv._consensus_round = lambda *a, **k: ([], 0.0, [], [], {})
srv._recognize_crops = lambda *a, **k: ([], 0.0, [])
srv._verify_suits = lambda *a, **k: ([], 0.0, [], [])
try:
    srv.recognize(jpeg(color=(20, 40, 60)))
finally:
    (srv._whole_players, srv._consensus_round, srv._recognize_crops, srv._verify_suits) = saved_w0
check('T0b первая ступень ждёт не дольше дедлайна (30 с)',
      _seen_tmo and 5 <= _seen_tmo[0] <= 30, _seen_tmo)

# TA: второй кадр серии — вторая ступень (консилиум) читает его (другое фото)
ALT = jpeg(color=(20, 200, 60))
res, prog, calls = run([[ph(0), ph(13, bad_card=DECK[0])]], [good], ([], 0.0, []), alt=ALT)
check('TA1 со вторым кадром: дубль на первой ступени -> чисто на консилиуме, tries=2',
      res.get('tries') == 2 and res.get('path') == 'consensus', res)
check('TA2 вторая ступень — консилиум на втором кадре (t=0), без повтора t=0.35',
      calls == [('whole', 0.0), ('consensus', 0.0)], calls)
check('TA3 прогресс: подпись «второй кадр»', any('второй кадр' in (p.get('stage') or '') for p in prog), prog)
imgs = run.imgs
check('TA4 вторая ступень получила именно второй кадр (цвет другой)',
      len(imgs) == 2 and imgs[0].getpixel((5, 5))[1] < 160 and imgs[1].getpixel((5, 5))[1] > 160,
      [im.getpixel((5, 5)) for im in imgs])
res, prog, calls = run([[ph(0), ph(13, bad_card=DECK[0])]], [dup1], (as_result(ph(0), ph(13)), 0.5, []),
                       alt=b'\xff\xd8\x00\xff\x00')
check('TA5 битый второй кадр — игнорируется, лестница без alt (повтор t=0.35)',
      len(calls) >= 2 and calls[1][1] == 0.35, calls)

# ── HTTP: /api/recognize/progress, /api/recognize/again ──
th = lambda t: hashlib.sha256(t.encode()).hexdigest()
devs = {'devices': [
    {'id': 'd0', 'th': th('tok0'), 'player': 0, 'label': 'p0', 'status': 'active', 'created': 1, 'last': 1},
    {'id': 'd1', 'th': th('tok1'), 'player': 1, 'label': 'p1', 'status': 'active', 'created': 1, 'last': 1},
    {'id': 'd9', 'th': th('tok9'), 'player': None, 'label': 'guest', 'status': 'active', 'created': 1, 'last': 1},
], 'invites': [], 'pin_sha': hashlib.sha256(b'ofc-pin:123456').hexdigest()}
json.dump(devs, open(os.path.join(SDIR, 'ofc-devices.json'), 'w'))

seen_alt = {}
def fake_recognize(raw, taken=None, progress=None, alt_jpeg=None):
    seen_alt.clear(); seen_alt['alt'] = alt_jpeg
    return {'ok': True, 'players': [ph(0)], 'warnings': [],
            'path': 'whole', 'tries': 2, 'escalated': False,
            'seconds': 0.1, 'cost': 0.2}
srv.recognize = fake_recognize
httpd = srv.ThreadingHTTPServer(('127.0.0.1', PORT), srv.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()

def req(method, path, tok=None, body=None, raw=None):
    h = {}
    if tok:
        h['Cookie'] = 'ofc_sess=' + tok
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    if raw is not None:
        h['Content-Type'] = 'image/jpeg'
    elif body is not None:
        h['Content-Type'] = 'application/json'
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

st, d = req('POST', '/api/recognize?taken=', 'tok1', raw=jpeg())
check('T6 recognize с job-less: 200 и tries в ответе', st == 200 and d.get('tries') == 2, (st, d))
check('T6b фото запомнено (место и устройство)', 'p:1' in srv.LAST_PHOTOS and 'd:d1' in srv.LAST_PHOTOS, list(srv.LAST_PHOTOS))

st, d = req('GET', '/api/recognize/progress?job=nope', 'tok1')
check('T7 progress неизвестного job -> 200 unknown', st == 200 and d['job'].get('unknown') is True, (st, d))

st, d = req('GET', '/api/recognize/progress?job=nope', None)
check('T7b progress без токена -> 401', st == 401, (st, d))

st, d = req('POST', '/api/recognize/alt', None, raw=jpeg())
check('T5e alt без токена -> 401', st == 401, (st, d))
st, d = req('POST', '/api/recognize/alt', 'tok1', raw=jpeg(color=(10, 10, 200)))
check('T5f alt с токеном -> 200', st == 200 and d.get('ok') is True, (st, d))
st, d = req('POST', '/api/recognize?job=&alt=1', 'tok1', raw=jpeg())
check('T5g названный alt передан в recognize (одноразово)', st == 200 and seen_alt.get('alt') is not None, (st, d))
st, d = req('POST', '/api/recognize?job=&alt=1', 'tok1', raw=jpeg())
check('T5h второй раз alt уже не подставляется', st == 200 and seen_alt.get('alt') is None, (st, d))

st, d = req('POST', '/api/recognize/again', 'tok1', {'slot': 1, 'taken': []})
check('T8 again по сохранённому фото -> 200, slot=1', st == 200 and d.get('slot') == 1, (st, d))
check('T8b в логе recognize_again есть запись', any(json.loads(l).get('event') == 'recognize_again'
                                                   for l in open(os.path.join(SDIR, 'ofc-recognize.log'))))

st, d = req('POST', '/api/recognize/again', 'tok1', {'slot': 6})
check('T9 again без сохранённого фото -> 409', st == 409, (st, d))

st, d = req('POST', '/api/recognize/again', 'tok9', {'slot': 1})
check('T10 гость again -> 403', st == 403, (st, d))

st, d = req('POST', '/api/recognize/again', 'tok1', {'slot': 99})
check('T11 плохой slot -> 400', st == 400, (st, d))

st, d = req('POST', '/api/recognize/again', 'tok1', {'slot': None})
check('T12 again по последнему фото устройства (slot=null) -> 200', st == 200 and d.get('by_dev') is True, (st, d))

# ── async-контракт (KeenDNS-прокси рвёт долгий POST и отдаёт HTML вместо JSON) ──
def wait_job(job, tok='tok1', limit=60):
    for _ in range(limit):
        _, d_ = req('GET', '/api/recognize/progress?job=' + job, tok)
        j = d_.get('job') or {}
        if j.get('result') or j.get('error'):
            return j
        time.sleep(0.05)
    return {}

st, d = req('POST', '/api/recognize?job=jT13', 'tok1', raw=jpeg())
check('T13 POST с job отвечает сразу 202 pending',
      st == 202 and d.get('pending') is True and d.get('job') == 'jT13', (st, d))
j = wait_job('jT13')
check('T13b результат приходит через progress (job.result)',
      bool((j.get('result') or {}).get('players')), j)

st, d = req('POST', '/api/recognize/again', 'tok1', {'slot': 6, 'job': 'jT14'})
check('T14 again с job -> 202 pending', st == 202 and d.get('pending') is True, (st, d))
j = wait_job('jT14')
check('T14b ошибка again приходит в job.error', 'фото не сохранилось' in (j.get('error') or ''), j)

st, d = req('POST', '/api/recognize/again', 'tok1', {'slot': 1, 'job': 'jT15'})
check('T15 again с job по сохранённому фото -> 202', st == 202, (st, d))
j = wait_job('jT15')
check('T15b результат again в job.result', bool((j.get('result') or {}).get('players')), j)

st, d = req('GET', '/api/recognize/stats', 'tok1')
check('T16 stats: 200, периоды и разбивка по первой модели',
      st == 200 and d.get('ok') is True and bool(d.get('all')) and 'today' in d
      and 'by_first_model' in d and any(s.get('no') == 1 for s in (d.get('ladder_alt') or [])), (st, d))
st, d = req('GET', '/api/recognize/stats', 'tok9')
check('T16b stats гостю -> 200', st == 200 and d.get('ok') is True, (st, d))
st, d = req('GET', '/api/recognize/stats', None)
check('T16c stats без токена -> 401', st == 401, (st, d))

httpd.shutdown()
shutil.rmtree(SDIR, ignore_errors=True)
print('── ИТОГО: %d провалов' % len(fails))
for f in fails:
    print('  FAIL:', f)
sys.exit(1 if fails else 0)
