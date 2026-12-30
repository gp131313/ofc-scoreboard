#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Юнит-тесты проверки мастей (без сети):
- порядок карт: линии 3/5/5 и слева направо внутри линии, в том числе при наклоне;
- _cards_canon: канонический порядок совпадает с cards_to_lines (позиционная сверка чтений);
- _reconcile_cards: цвет пикселей решает, переспрос решает, «не смогли» — оставляем первое чтение;
- _verify_suits: правка применяется; правка с дублем решается переспросом спорной
  карты и пары, а если не решилась — первое чтение с предупреждением;
- parse_json: при отсутствии/битом JSON бросает JSONError с сырым ответом в .raw.
Запуск: python3 tests/test_verify.py"""
import importlib.util, math, os, sys, tempfile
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


# 13 разных червовых карт (в колоде дублей нет)
NAMES = ['Ah', 'Kh', 'Qh', 'Jh', 'Th', '9h', '8h', '7h', '6h', '5h', '4h', '3h', '2h']


def make_cards(rot=0.0):
    """13 карт: верх (3), середина (5), низ (5) — в перепутанном порядке и с наклоном."""
    cards, k = [], 0
    for y, n in ((100, 3), (300, 5), (500, 5)):
        for j in range(n):
            x = 100 + j * 60
            a = math.radians(rot)
            rx = 500 + (x - 500) * math.cos(a) - (y - 500) * math.sin(a)
            ry = 500 + (x - 500) * math.sin(a) + (y - 500) * math.cos(a)
            cards.append((NAMES[k], rx, ry))
            k += 1
    return [cards[i] for i in range(13)][::-1]       # перетасовать


# ── 1. линии и порядок внутри линии ───────────────────────────────────────────
for rot in (0.0, 12.0):
    cards = make_cards(rot)
    lines = srv.cards_to_lines(cards)
    check('rot=%.0f линии 3/5/5' % rot,
          len(lines['top']) == 3 and len(lines['mid']) == 5 and len(lines['bot']) == 5, lines)
    if rot == 0.0:
        check('rot=0 верх слева направо', lines['top'] == NAMES[:3], lines['top'])
        check('rot=0 середина слева направо', lines['mid'] == NAMES[3:8], lines['mid'])
        check('rot=0 низ слева направо', lines['bot'] == NAMES[8:], lines['bot'])
    canon = srv._cards_canon(cards)
    check('rot=%.0f канон == lines' % rot,
          [c[0] for c in canon] == lines['top'] + lines['mid'] + lines['bot'],
          [c[0] for c in canon])

# ── 2. _reconcile_cards ───────────────────────────────────────────────────────
im = Image.new('RGB', (200, 200), (255, 255, 255))
cards2 = [('Ah', 100.0, 100.0), ('Kh', 120.0, 100.0)]
saved_red, saved_ask, saved_step = srv._card_is_red, srv._ask_one_card, srv._step_px
srv._step_px = lambda *a, **k: 40.0

srv._card_is_red = lambda *a: None
srv._ask_one_card = lambda *a: None
out, fixes, unsure = srv._reconcile_cards(im, cards2, ['Ah', 'Kh'])
check('2a совпадение: fixes/unsure пусто', not fixes and not unsure and out == cards2, (out, fixes, unsure))

srv._card_is_red = lambda *a: True          # пиксели красные
out, fixes, unsure = srv._reconcile_cards(im, cards2, ['As', 'Kh'])
check('2b цвет подтверждает первое: остаётся Ah без правок',
      not fixes and not unsure and out[0][0] == 'Ah', (out, fixes, unsure))

srv._card_is_red = lambda *a: False         # пиксели чёрные
out, fixes, unsure = srv._reconcile_cards(im, cards2, ['As', 'Kh'])
check('2c цвет против первого: правка Ah→As',
      out[0][0] == 'As' and fixes == [{'from': 'Ah', 'to': 'As'}] and not unsure,
      (out, fixes, unsure))

# 2d. обе масти красные (Ah vs Ad) — цвет не различает → точечный переспрос
srv._card_is_red = lambda *a: True
srv._ask_one_card = lambda *a: 'Ad'
out, fixes, unsure = srv._reconcile_cards(im, cards2, ['Ad', 'Kh'])
check('2d переспрос: Ad → правка Ah→Ad',
      out[0][0] == 'Ad' and fixes == [{'from': 'Ah', 'to': 'Ad'}] and not unsure, (out, fixes, unsure))

srv._ask_one_card = lambda *a: None
out, fixes, unsure = srv._reconcile_cards(im, cards2, ['Ad', 'Kh'])
check('2e переспрос без ответа → первое чтение, unsure',
      out[0][0] == 'Ah' and not fixes and unsure == ['Ah/Ad'], (out, fixes, unsure))

srv._ask_one_card = lambda *a: 'As'
out, fixes, unsure = srv._reconcile_cards(im, cards2, ['Ad', 'Kh'])
check('2f переспрос противоречит цвету → первое чтение, unsure',
      out[0][0] == 'Ah' and not fixes and unsure == ['Ah/Ad'], (out, fixes, unsure))

srv._card_is_red, srv._ask_one_card, srv._step_px = saved_red, saved_ask, saved_step

# ── 3. _verify_suits: правка применяется / дубль отвергается ───────────────────
def player():
    c = srv._cards_canon(make_cards(0.0))
    return {'position': 'bottom', 'bbox': [0, 0, 100, 100], 'cards': c,
            'top': NAMES[:3], 'mid': NAMES[3:8], 'bot': NAMES[8:]}


def result0():
    return [{'position': 'bottom', 'top': list(NAMES[:3]), 'mid': list(NAMES[3:8]),
             'bot': list(NAMES[8:])}]


saved_vr = srv._verify_read
srv._card_is_red = lambda *a: True          # красные
srv._ask_one_card = lambda *a: None

# 3a. второе чтение дало 'As' (чёрная) там, где пиксели чёрные → правка применена
second = list(NAMES)
second[0] = 'As'
srv._verify_read = lambda im, p, timeout=240: (list(second), 0.0)
srv._card_is_red = lambda *a: False
res, cost, warns, fixes = srv._verify_suits(im, [player()], result0(), 1, None)
check('3a правка масти без дубля применена',
      not warns and res[0]['top'][0] == 'As' and fixes and fixes[0]['from'] == 'Ah',
      (res, warns, fixes))

# 3b. правка создаёт дубль ('Ah' -> 'Kh'); оба переспроса подтверждают дубль → первое
second2 = list(NAMES)
second2[0] = 'Kh'
srv._verify_read = lambda im, p, timeout=240: (list(second2), 0.0)
srv._card_is_red = lambda *a: True
srv._ask_one_card = lambda *a: 'Kh'
res, cost, warns, fixes = srv._verify_suits(im, [player()], result0(), 1, None)
check('3b дубль не разрешён → первое чтение, предупреждение',
      any('масть не подтверждена: Ah/Kh' in w for w in warns)
      and res[0]['top'][0] == 'Ah' and not fixes,
      (warns, res, fixes))

# 3d. правка с дублем: переспрос спорной карты дал другую ('Ad') → применяем Ad
srv._ask_one_card = lambda *a: 'Ad'
res, cost, warns, fixes = srv._verify_suits(im, [player()], result0(), 1, None)
check('3d дубль: переспрос спорной → Ad',
      not warns and res[0]['top'][0] == 'Ad'
      and fixes == [{'from': 'Ah', 'to': 'Ad', 'position': 'bottom'}],
      (warns, res[0]['top'][:2], fixes))

# 3e. переспрос подтвердил 'Kh' (дубль), переспрос пары (Kh) дал 'Ks' → обе правки
srv._ask_one_card = lambda im, cxy, step: 'Kh' if cxy[0] == 'Ah' else 'Ks'
res, cost, warns, fixes = srv._verify_suits(im, [player()], result0(), 1, None)
check('3e дубль: переспрос пары → Ah→Kh и Kh→Ks',
      not warns and res[0]['top'][:3] == ['Kh', 'Ks', 'Qh']
      and {(f['from'], f['to']) for f in fixes} == {('Ah', 'Kh'), ('Kh', 'Ks')},
      (warns, res[0]['top'][:3], fixes))

# 3f. дубль с картой, выложенной другим игроком (taken): голоса Ah и Ad, Ad занят →
# берём свободный вариант того же ранга (Ah), без предупреждения
srv._ask_one_card = lambda *a: 'Ad'
second3 = list(NAMES)
second3[0] = 'Ad'
srv._verify_read = lambda im, p, timeout=240: (list(second3), 0.0)
res, cost, warns, fixes = srv._verify_suits(im, [player()], result0(), 1, ['Ad'])
check('3f дубль с taken → свободный вариант того же ранга (Ah)',
      not warns and res[0]['top'][0] == 'Ah' and not fixes,
      (warns, res[0]['top'][:2], fixes))

# 3g. JSONError несёт сырой ответ модели (для лога, не для UI)
try:
    srv.parse_json('не json, а просто текст модели')
    check('3g JSONError', False, 'исключения не было')
except srv.JSONError as e:
    check('3g JSONError с raw', 'нет JSON' in str(e) and 'текст модели' in e.raw, (str(e), e.raw))

# 3c. второе чтение не удалось → предупреждение, результат не тронут
srv._verify_read = lambda im, p, timeout=240: (None, 0.0)
res, cost, warns, fixes = srv._verify_suits(im, [player()], result0(), 1, None)
check('3c второе чтение не удалось → предупреждение',
      any('не удалось' in w for w in warns) and not fixes, (warns, res))

srv._verify_read = saved_vr
srv._card_is_red, srv._ask_one_card = saved_red, saved_ask
# ── 4. _ask_one_card: чёрная масть — второй кроп-переспрос сильной моделью ────
saved_askf = srv.ask


def mk_ask(answers):
    seq = list(answers)
    seen = []

    def f(*a, **k):
        seen.append(k.get('model'))
        return (seq.pop(0), 0.0)
    return f, seen


srv.ask, seen = mk_ask(['{"c":"Js"}', '{"c":"Js"}', '{"c":"Js"}'])
r = srv._ask_one_card(im, ('Js', 100.0, 100.0), 40.0)
check('4a чёрная масть: три запроса (база → Pro → Pro крупнее), ответ Js',
      r == 'Js' and len(seen) == 3 and seen[1] == srv.MODEL_PRO and seen[2] == srv.MODEL_PRO,
      (r, seen))

srv.ask, seen = mk_ask(['{"c":"Js"}', '{"c":"Jc"}', '{"c":"Qc"}'])
r = srv._ask_one_card(im, ('Js', 100.0, 100.0), 40.0)
check('4b чёрная масть: переспросы разошлись и по рангу → None (карта спорная)',
      r is None, (r, seen))

srv.ask = saved_askf


print('── ИТОГО: %d провалов' % FAIL)
sys.exit(1 if FAIL else 0)
