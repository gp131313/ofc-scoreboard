#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Юнит-тесты локального голоса фермы (без сети):
- farm_key: приоритет FARM_API_KEY в окружении, потом FARM_KEY_NAME из ENV_PATH;
- _farm_players: тело запроса (модель, enable_thinking=False, data-url JPEG), разбор ответа,
  пустой content → ValueError;
- _farm_canon_for: выбор расклада по IoU bbox, неполный расклад → None;
- _verify_suits(farm=...): ферма — третий голос, 2:1 решает без переспроса;
- recognize(): голос стартует на первой ступени, не повторяется на следующих,
  недоступность фермы не ломает распознавание.
Запуск: python3 tests/test_farm.py"""
import base64, importlib.util, io, json, os, sys, tempfile
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ['OFC_STATE_DIR'] = tempfile.mkdtemp(prefix='ofc-test-')
spec = importlib.util.spec_from_file_location(
    'ofcserver', os.path.join(HERE, '..', 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

PASS = FAIL = 0


def check(name, cond, detail=None):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('PASS', name)
    else:
        FAIL += 1
        print('FAIL', name, detail if detail is not None else '')


# ── 1. farm_key ───────────────────────────────────────────────────────────────
tmp_env = tempfile.mktemp(prefix='ofc-env-', suffix='.env')
with open(tmp_env, 'w') as f:
    f.write("# comment\nHERMES_CUSTOM_FARM_API_KEY=fromfile\n")

saved_env_path, saved_fk, saved_env_key = srv.ENV_PATH, os.environ.pop('FARM_API_KEY', None), os.environ.get('HERMES_CUSTOM_FARM_API_KEY')
srv.ENV_PATH = tmp_env
os.environ.pop('HERMES_CUSTOM_FARM_API_KEY', None)
check('1a ключ читается из ENV_PATH', srv.farm_key() == 'fromfile', srv.farm_key())
os.environ['FARM_API_KEY'] = 'fromenv'
check('1b FARM_API_KEY в окружении приоритетнее', srv.farm_key() == 'fromenv', srv.farm_key())
os.environ.pop('FARM_API_KEY')
srv.ENV_PATH = tmp_env + '.missing'
check('1c нет файла и нет env → пусто', srv.farm_key() == '')
srv.ENV_PATH = saved_env_path

# ── 2. _farm_players ──────────────────────────────────────────────────────────
NAMES = ['As', 'Ks', 'Qs', 'Js', 'Ts', '9s', '8s', '7s', '6s', '5s', '4s', '3s', '2s']


def make_cards():
    cards, k = [], 0
    for y, n in ((100, 3), (300, 5), (500, 5)):
        for j in range(n):
            cards.append((NAMES[k], 100 + j * 60, y))
            k += 1
    return cards


def answer_json(cards, bbox=(100, 100, 800, 600)):
    return json.dumps({'players': [{'position': 'bottom', 'bbox': list(bbox),
                                    'cards': [{'c': c, 'x': x, 'y': y} for c, x, y in cards]}]})


class FakeResp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


img = Image.new('RGB', (200, 200), (255, 255, 255))
saved_urlopen, saved_farm_key = srv.urllib.request.urlopen, srv.farm_key
srv.farm_key = lambda: 'testkey'
seen = {}


def fake_urlopen(req, timeout=None):
    seen['url'] = req.full_url
    seen['auth'] = req.get_header('Authorization')
    seen['timeout'] = timeout
    seen['body'] = json.loads(req.data.decode())
    return FakeResp({'choices': [{'message': {'content': answer_json(make_cards())},
                                  'finish_reason': 'stop'}]})


srv.urllib.request.urlopen = fake_urlopen
pls, secs = srv._farm_players(img, taken=['Ah'])
body = seen['body']
check('2a _farm_players: адрес и ключ', seen['url'] == srv.FARM_BASE + '/chat/completions'
      and seen['auth'] == 'Bearer testkey', (seen['url'], seen['auth']))
check('2b тело: модель, температура, enable_thinking=False, max_tokens',
      body['model'] == srv.FARM_MODEL and body['temperature'] == 0
      and body['chat_template_kwargs'] == {'enable_thinking': False}
      and body['max_tokens'] == 8000, body)
content = body['messages'][0]['content']
check('2c картинка data-url JPEG + хинт taken в тексте',
      content[1]['image_url']['url'].startswith('data:image/jpeg;base64,')
      and 'Ah' in content[0]['text'], content[0]['text'][-120:])
check('2d разбор: 1 расклад, 13 карт, линии, секунды',
      len(pls) == 1 and pls[0]['lines'] is not None
      and len(pls[0]['lines']['top']) == 3 and len(pls[0]['lines']['mid']) == 5
      and len(pls[0]['lines']['bot']) == 5 and isinstance(secs, float), (pls, secs))

srv.urllib.request.urlopen = lambda req, timeout=None: FakeResp(
    {'choices': [{'message': {'content': ''}, 'finish_reason': 'length'}]})
try:
    srv._farm_players(img)
    ok_empty = False
except ValueError as e:
    ok_empty = 'пустой ответ фермы' in str(e)
check('2e пустой content → ValueError', ok_empty)

srv.urllib.request.urlopen = lambda req, timeout=None: FakeResp(
    {'choices': [{'message': {'content': 'не json'}, 'finish_reason': 'stop'}]})
try:
    srv._farm_players(img)
    ok_bad = False
except Exception:
    ok_bad = True
check('2f не-JSON → исключение (голос пропускается)', ok_bad)

srv.farm_key = lambda: ''
try:
    srv._farm_players(img)
    ok_nokey = False
except RuntimeError as e:
    ok_nokey = 'нет ключа фермы' in str(e)
check('2g без ключа → RuntimeError', ok_nokey)
srv.farm_key, srv.urllib.request.urlopen = saved_farm_key, saved_urlopen

# ── 3. _farm_canon_for ────────────────────────────────────────────────────────
cards = make_cards()
farm_ok = [{'position': 'bottom', 'bbox': [0.0, 0.0, 1.0, 1.0], 'cards': cards,
            'lines': srv.cards_to_lines(cards)}]
farm_bad = [{'position': 'bottom', 'bbox': [0.0, 0.0, 1.0, 1.0], 'cards': cards[:12], 'lines': None}]
p = {'position': 'bottom', 'bbox': [0.0, 0.0, 1.0, 1.0]}
check('3a полный расклад → канон из 13 карт',
      srv._farm_canon_for(p, farm_ok) == [c[0] for c in srv._cards_canon(cards)],
      srv._farm_canon_for(p, farm_ok))
check('3b неполный расклад → None', srv._farm_canon_for(p, farm_bad) is None)
check('3c фермы нет → None', srv._farm_canon_for(p, None) is None)
two = [{'position': 'top', 'bbox': [0.0, 0.0, 0.2, 0.2], 'cards': cards,
        'lines': srv.cards_to_lines(cards)},
       {'position': 'bottom', 'bbox': [0.5, 0.5, 1.0, 1.0], 'cards': cards,
        'lines': srv.cards_to_lines(cards)}]
q = {'position': 'bottom', 'bbox': [0.5, 0.5, 1.0, 1.0]}
check('3d выбор расклада по IoU bbox', srv._farm_canon_for(q, two) is not None
      and len(srv._farm_canon_for(q, two)) == 13)


# ── 4. _verify_suits(farm=...) — ферма как третий голос ───────────────────────
def player():
    c = srv._cards_canon(cards)
    return {'position': 'bottom', 'bbox': [0, 0, 100, 100], 'cards': c,
            'top': NAMES[:3], 'mid': NAMES[3:8], 'bot': NAMES[8:]}


def result0():
    return [{'position': 'bottom', 'top': list(NAMES[:3]), 'mid': list(NAMES[3:8]),
             'bot': list(NAMES[8:])}]


saved_vr, saved_red, saved_ask = srv._verify_read, srv._card_is_red, srv._ask_one_card
srv._card_is_red = lambda *a: False          # пиксели чёрные (все карты — пики)
asked = []
srv._ask_one_card = lambda *a: (asked.append(a), None)[1]

# 4a. облако-verify ошиблось (Ac вместо As), база и ферма — As → 2:1, правки нет
second = list(NAMES)
second[0] = 'Ac'
srv._verify_read = lambda im_, p_, timeout=240: (list(second), 0.0)
res, cost, warns, fixes = srv._verify_suits(img, [player()], result0(), 1, None, farm=[farm_ok[0]])
check('4a голос фермы перевешивает ошибочный verify (2:1), без переспроса',
      res[0]['top'][0] == 'As' and not fixes and not warns and not asked,
      (res[0]['top'], fixes, warns, asked))

# 4b. ферма ошиблась (Ac), облако-verify и база — As → 2:1, правки нет
srv._verify_read = lambda im_, p_, timeout=240: (list(NAMES), 0.0)
farm_err = list(NAMES)
farm_err[0] = 'Ac'
farm_only_err = [{'position': 'bottom', 'bbox': [0.0, 0.0, 1.0, 1.0],
                  'cards': [(farm_err[i], cards[i][1], cards[i][2]) for i in range(13)],
                  'lines': srv.cards_to_lines([(farm_err[i], cards[i][1], cards[i][2]) for i in range(13)])}]
res, cost, warns, fixes = srv._verify_suits(img, [player()], result0(), 1, None, farm=farm_only_err)
check('4b ошибка фермы s<->c не портит верное чтение (2:1)',
      res[0]['top'][0] == 'As' and not fixes and not warns and not asked,
      (res[0]['top'], fixes, warns, asked))

# 4c. verify не ответило, ферма дала ошибочную s<->c → 1:1, цвет не различает
#     → переспрос; переспрос вернул As → правки нет
srv._verify_read = lambda im_, p_, timeout=240: (None, 0.0)
srv._ask_one_card = lambda *a: (asked.append(a), 'As')[1]
res, cost, warns, fixes = srv._verify_suits(img, [player()], result0(), 1, None, farm=farm_only_err)
check('4c verify упало, ферма спорит: решает кроп-переспрос (As), предупреждения нет',
      res[0]['top'][0] == 'As' and not fixes and not any('масть не подтверждена' in w for w in warns),
      (res[0]['top'], fixes, warns, len(asked)))

# 4d. то же, но переспрос не помог → unsure-предупреждение (голос фермы не глушит проблему)
srv._ask_one_card = lambda *a: None
res, cost, warns, fixes = srv._verify_suits(img, [player()], result0(), 1, None, farm=farm_only_err)
check('4d переспрос не помог → предупреждение «масть не подтверждена»',
      any('масть не подтверждена' in w for w in warns), warns)

srv._verify_read, srv._card_is_red, srv._ask_one_card = saved_vr, saved_red, saved_ask


# ── 5. recognize(): ферма на первой ступени, без повтора, ошибка не ломает ────
def jpeg():
    b = io.BytesIO()
    img.save(b, 'JPEG')
    return b.getvalue()


def ph_ok():
    return {'position': 'bottom', 'lines': {'top': NAMES[:3], 'mid': NAMES[3:8], 'bot': NAMES[8:]},
            'cards': cards, 'bbox': [0.0, 0.0, 1.0, 1.0]}


def as_result(pls):
    return [{'position': x['position'], 'top': x['lines']['top'], 'mid': x['lines']['mid'],
             'bot': x['lines']['bot'], 'bbox': x['bbox']} for x in pls]


farm_calls = []
saved_w, saved_v, saved_f = srv._whole_players, srv._verify_suits, srv._farm_players
srv._verify_suits = lambda im_, pls, result, deck_limit, taken=None, farm=None, deadline=None: (result, 0.01, [], [])


def whole_ok(im_, temperature=0, taken=None, model=None, timeout=240):
    return [ph_ok()], 0.02


def farm_ok_fn(im_, taken=None, timeout=None):
    farm_calls.append(1)
    return [{'position': 'bottom', 'bbox': [0.0, 0.0, 1.0, 1.0], 'cards': cards,
             'lines': srv.cards_to_lines(cards)}], 5.0


srv._whole_players, srv._farm_players = whole_ok, farm_ok_fn
try:
    res = srv.recognize(jpeg())
finally:
    srv._whole_players, srv._farm_players = saved_w, saved_f
check('5a чистое фото: ферма вызвана 1 раз, ответ несёт farm.ok/seconds/players',
      len(farm_calls) == 1 and res.get('farm', {}).get('ok') is True
      and res['farm'].get('players') == 1 and res['farm'].get('seconds') == 5.0,
      (len(farm_calls), res.get('farm')))

# 5b. ферма недоступна → распознавание всё равно проходит, farm.ok=False с ошибкой
farm_calls.clear()
srv._whole_players = whole_ok
srv._farm_players = lambda im_, taken=None, timeout=None: (_ for _ in ()).throw(
    RuntimeError('connection refused'))
try:
    res2 = srv.recognize(jpeg())
finally:
    srv._whole_players, srv._farm_players = saved_w, saved_f
check('5b ферма упала: результат тот же, farm.ok=False + error',
      res2.get('players') and len(res2['players']) == 1
      and res2.get('farm', {}).get('ok') is False
      and 'connection refused' in (res2['farm'].get('error') or ''),
      (res2.get('farm'), bool(res2.get('players'))))

# 5c. на второй ступени (whole с проблемой) ферма не вызывается повторно
farm_calls.clear()
state = {'n': 0}


def whole_dup_first(im_, temperature=0, taken=None, model=None, timeout=240):
    state['n'] += 1
    if state['n'] == 1:               # первое чтение: дубль (проблема)
        return [ph_ok()], 0.02
    return [], 0.02                   # дальше — пусто, чтобы лестница шла до конца


srv._whole_players = whole_dup_first
srv._farm_players = farm_ok_fn
srv._consensus_round = lambda im_, taken=None, temperature=0, budget=None: ([], 0.01, [], [], {'models': []})
srv._recognize_crops = lambda im_, taken=None, temperature=0, deadline=None: ([], 0.01, [])
saved_c, saved_cr = srv._consensus_round, srv._recognize_crops
try:
    srv.recognize(jpeg())
finally:
    srv._whole_players, srv._farm_players = saved_w, saved_f
    srv._consensus_round, srv._recognize_crops = saved_c, saved_cr
check('5c на последующих ступенях голос фермы не перезапускается', len(farm_calls) == 1,
      len(farm_calls))
srv._verify_suits = saved_v

print('── ИТОГО: %d провалов' % FAIL)
sys.exit(1 if FAIL else 0)
