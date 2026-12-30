#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Юнит-тесты консилиума мастей (ofc-v106, без сети):
- _reconcile_multi: 2 голоса из 3 — принято без переспроса; 2:1 с противоречием цвета —
  переспрос; 1:1:1 — цвет, потом переспрос;
- _consensus_round: три модели читают фото, голосование исправляет ошибку одной;
  упавшая модель попадает в failed, ответ строится по двум;
- _consensus_reads: параллельный вызов трёх моделей и суммарная цена.
Запуск: python3 tests/test_consensus.py
"""
import importlib.util, math, os, sys, tempfile, time
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ['OFC_STATE_DIR'] = tempfile.mkdtemp(prefix='ofc-cons-')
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


NAMES = ['Ah', 'Kh', 'Qh', 'Jh', 'Th', '9h', '8h', '7h', '6h', '5h', '4h', '3h', '2h']
im = Image.new('RGB', (200, 200), (255, 255, 255))


def coords():
    out, k = [], 0
    for y, n in ((100, 3), (300, 5), (500, 5)):
        for j in range(n):
            out.append((NAMES[k], 100.0 + j * 60, float(y)))
            k += 1
    return out


CARDS = coords()
saved = (srv._card_is_red, srv._ask_one_card, srv._step_px)
srv._step_px = lambda *a, **k: 40.0

# ── 1. _reconcile_multi ────────────────────────────────────────────────────────
calls = {'ask': 0}
def fake_ask(*a, **k):
    calls['ask'] += 1
    return None
srv._card_is_red = lambda *a: None
srv._ask_one_card = fake_ask

# 1a: три голоса, двое согласны (Ah), третий (Ad) — принято без переспроса
out, fixes, unsure = srv._reconcile_multi(im, CARDS, [list(NAMES[:1]) + NAMES[1:],
                                                       ['Ad'] + NAMES[1:]])
check('1a 2 из 3 — принято без переспроса', out == CARDS and not fixes and not unsure
      and calls['ask'] == 0, (out[:1], fixes, unsure, calls))

# 1b: 2:1 — цвет противоречит большинству, переспрос решает
calls['ask'] = 0
srv._card_is_red = lambda *a: True          # пиксели красные, а большинство говорит As (чёрная)
srv._ask_one_card = lambda *a: 'Ad'
votes = ['As', 'As', 'Ad']                  # 2 голоса за As (чёрную), один за Ad (красную)
out, fixes, unsure = srv._reconcile_multi(im, [('As',) + CARDS[0][1:]] + CARDS[1:],
                                          [['As'] + NAMES[1:], ['Ad'] + NAMES[1:]])
check('1b 2:1 и цвет против большинства -> переспрос дал Ad',
      out[0][0] == 'Ad' and fixes == [{'from': 'As', 'to': 'Ad'}] and not unsure,
      (out[:1], fixes, unsure))

# 1c: 1:1:1 — цвет: единственный подходящий вариант (As — чёрная при red=False)
srv._card_is_red = lambda *a: False
srv._ask_one_card = fake_ask
out, fixes, unsure = srv._reconcile_multi(im, [('Ah',) + CARDS[0][1:]] + CARDS[1:],
                                          [['As'] + NAMES[1:], ['Ad'] + NAMES[1:]])
check('1c 1:1:1 цвет решает (As чёрная)', out[0][0] == 'As' and fixes == [{'from': 'Ah', 'to': 'As'}]
      and not unsure, (out[:1], fixes, unsure))

# 1d: 1:1:1, все три красные (Ah/Ad/Ah?) — цвет не различает, решает переспрос
srv._card_is_red = lambda *a: True
srv._ask_one_card = lambda *a: 'Ad'
out, fixes, unsure = srv._reconcile_multi(im, [('Ah',) + CARDS[0][1:]] + CARDS[1:],
                                          [['Ad'] + NAMES[1:], ['As'] + NAMES[1:]])
check('1d 1:1:1 цвет не различает -> переспрос Ad', out[0][0] == 'Ad' and not unsure,
      (out[:1], fixes, unsure))

# 1e: переспрос не ответил — базовое чтение и спор
srv._ask_one_card = fake_ask
out, fixes, unsure = srv._reconcile_multi(im, [('Ah',) + CARDS[0][1:]] + CARDS[1:],
                                          [['Ad'] + NAMES[1:], ['As'] + NAMES[1:]])
check('1e переспрос не ответил -> базовое чтение, unsure', out[0][0] == 'Ah' and not fixes
      and len(unsure) == 1 and unsure[0].startswith('Ah/'), (out[:1], fixes, unsure))

# 1f: 2:1, цвет уверенно против большинства, переспрос молчит -> берём единственный
# вариант нужного цвета (цвет пикселей надёжнее голосов), без unsure
srv._card_is_red = lambda *a: True          # красная
srv._ask_one_card = fake_ask
out, fixes, unsure = srv._reconcile_multi(im, [('As',) + CARDS[0][1:]] + CARDS[1:],
                                          [['As'] + NAMES[1:], ['Ad'] + NAMES[1:]])
check('1f 2:1 цвет против большинства, переспрос молчит -> единственный красный (Ad)',
      out[0][0] == 'Ad' and fixes == [{'from': 'As', 'to': 'Ad'}] and not unsure,
      (out[:1], fixes, unsure))

srv._card_is_red, srv._ask_one_card, srv._step_px = saved

# 1x: выбранный вариант уже выложен у другого игрока (taken) → берём свободный того же ранга
srv._card_is_red = lambda *a: None
srv._ask_one_card = fake_ask
out, fixes, unsure = srv._reconcile_multi(im, [('Jl',) + CARDS[0][1:]] + CARDS[1:],
                                          [['Jc'] + NAMES[1:]], taken=['Jl'])
check('1x taken: выбранная карта занята → свободная того же ранга (Jc)',
      out[0][0] == 'Jc' and fixes == [{'from': 'Jl', 'to': 'Jc'}] and not unsure,
      (out[:1], fixes, unsure))

# 1y: nobody: замена не нужна, если взятая карта единственно доступный вариант
out, fixes, unsure = srv._reconcile_multi(im, CARDS, [list(NAMES)], taken=[NAMES[0]])
check('1y taken: единогласно выбранная взятая карта — не трогаем',
      out[0][0] == NAMES[0] and not fixes, (out[:1], fixes, unsure))

# ── 2. _consensus_round: три модели голосуют по фото ───────────────────────────
def pl(pos, cards):
    return {'position': pos,
            'lines': {'top': cards[:3], 'mid': cards[3:8], 'bot': cards[8:]},
            'cards': [(c, 100.0 + (i % 5) * 60, 100.0 + (i // 5) * 200) for i, c in enumerate(cards)],
            'bbox': [0, 0, 1000, 1000]}


saved_wp = srv._whole_players
srv._card_is_red = lambda *a: None
srv._ask_one_card = fake_ask


def run_round(answers_map, error_model=None):
    """answers_map: {model: [cards13]} — что вернёт каждая модель; error_model — упадёт."""
    calls_m = []

    def fake_wp(im_, temperature=0, taken=None, model=None, timeout=240):
        calls_m.append(model)
        if model == error_model:
            raise RuntimeError('boom')
        return [pl('bottom', answers_map[model])], 0.1

    srv._whole_players = fake_wp
    try:
        return srv._consensus_round(im), calls_m
    finally:
        srv._whole_players = saved_wp


haiku_bad = list(NAMES)
haiku_bad[0] = 'Kh'                # haiku ошиблась мастью (Ah → Kh)
(res, cost, warns, fixes, info), called = run_round({srv.MODEL: NAMES,
                                                     srv.MODEL_VERIFY: haiku_bad,
                                                     srv.MODEL_QWEN: NAMES})
check('2a три модели вызваны (все три семейства)',
      set(called) == set(srv.CONSENSUS_MODELS), called)
check('2b 2 из 3 исправили масть haiku', res[0]['top'][0] == 'Ah' and not warns
      and not fixes, (res[0]['top'][:2], warns, fixes))
check('2c цена — сумма трёх (0.3), модели в info',
      abs(cost - 0.3) < 1e-9 and info['models'] == ['Gemini 3.1 Flash Lite', 'Gemini Flash latest',
                                                     'Qwen 3.8 Flash'], (cost, info))
check('2d в info голоса: позиция bottom, один разногласный голос, без unsure',
      info['votes']['bottom']['disagree'] == 1 and not info['unsure']
      and info['votes']['bottom']['who'] == ['Gemini 3.1 Flash Lite', 'Gemini Flash latest',
                                             'Qwen 3.8 Flash'], info['votes'])

# 2e: одна модель упала — работают две, ошибка в failed
worse = list(NAMES)
worse[0] = 'As'                    # haiku: чужая масть; qwen упал
(res, cost, warns, fixes, info), called = run_round({srv.MODEL: NAMES,
                                                     srv.MODEL_VERIFY: worse,
                                                     srv.MODEL_QWEN: NAMES},
                                                    error_model=srv.MODEL_QWEN)
check('2e упавшая модель в failed, голосуют две', info['failed']
      and info['failed'][0]['model'] == 'Qwen 3.8 Flash' and len(info['models']) == 2, info)
check('2f две модели разошлись: цвет None -> переспрос (мок None) -> базовое чтение + unsure',
      res[0]['top'][0] == 'Ah' and any('масть не подтверждена' in w for w in warns)
      and info['unsure'], (res[0]['top'][:2], warns, info['unsure']))
check('2f2 неуверенные масти попадают в info.unsure_count (повод для эскалации)',
      info.get('unsure_count', 0) >= 1, info)

# 2g: все модели упали — пустой result, предупреждение
(res, cost, warns, fixes, info), called = run_round({srv.MODEL: NAMES, srv.MODEL_VERIFY: NAMES,
                                                     srv.MODEL_QWEN: NAMES},
                                                    error_model=srv.MODEL)
srv._whole_players = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('down'))
res, cost, warns, fixes, info = srv._consensus_round(im)
srv._whole_players = saved_wp
check('2g все модели упали -> пустой result и предупреждение',
      res == [] and any('ни одна модель' in w for w in warns), (res, warns))

# 2h: бюджет ступени — голоса ждут не дольше бюджета, переспрос по истёкшему дедлайну не идёт
seen_tmo = []


def wp_tmo(im_, temperature=0, taken=None, model=None, timeout=240):
    seen_tmo.append(timeout)
    return [pl('bottom', NAMES)], 0.1


srv._whole_players = wp_tmo
res, cost, warns, fixes, info = srv._consensus_round(im, budget=12)
srv._whole_players = saved_wp
check('2h голоса консилиума ждут не дольше бюджета ступени',
      bool(seen_tmo) and max(seen_tmo) <= 12.0, seen_tmo)

asked2 = []
saved_ask2 = srv._ask_one_card
srv._ask_one_card = lambda *a, **k: (asked2.append(a), 'As')[1]
out = srv._ask_with_deadline(im, ('Ah', 100.0, 100.0), 40.0, time.time() - 1)
srv._ask_one_card = saved_ask2
check('2i истёкший бюджет -> переспроса нет (карта остаётся спорной)',
      out is None and not asked2, (out, asked2))

print('── ИТОГО: %d провалов' % FAIL)
sys.exit(1 if FAIL else 0)
