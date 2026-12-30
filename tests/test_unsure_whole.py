#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тест: неподтверждённая масть на первой ступени (whole) — проблема для лестницы.
Раньше clean_result проверял только дубли/'??'/неполный расклад, а unsure из
_verify_suits (предупреждение «масть не подтверждена: Jc/Js») молча оставался
с первой догадкой — эскалации не было. Теперь ступень не положительная и
лестница идёт дальше (консилиум, кропы Pro).
Без сети: _whole_players/_consensus_round/_recognize_crops/_verify_suits/_farm_players замоканы.
Запуск: python3 tests/test_unsure_whole.py
"""
import importlib.util, io, os, tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ['OFC_STATE_DIR'] = tempfile.mkdtemp(prefix='ofc-unsure-')
spec = importlib.util.spec_from_file_location(
    'ofcserver', os.path.join(REPO, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

from PIL import Image

fails = []


def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' | ' + str(extra)) if extra and not cond else ''))
    if not cond:
        fails.append(name)


def jpeg(w=400, h=300, color=(120, 130, 140)):
    b = io.BytesIO()
    Image.new('RGB', (w, h), color).save(b, 'JPEG')
    return b.getvalue()


RANKS = '23456789TJQKA'
SUITS = 'shdc'
DECK = [r + s for s in SUITS for r in RANKS]


def ph(offset=0):
    c = DECK[offset:offset + 13]
    return {'position': 'bottom', 'top': c[:3], 'mid': c[3:8], 'bot': c[8:13], 'bbox': [10, 10, 900, 900]}


def whole_of(p):
    return [{'position': p['position'],
             'lines': {'top': p['top'], 'mid': p['mid'], 'bot': p['bot']},
             'cards': [(c, 1.0, 1.0) for c in p['top'] + p['mid'] + p['bot']],
             'bbox': p['bbox']}]


def as_result(p):
    return [{'position': p['position'], 'top': p['top'], 'mid': p['mid'], 'bot': p['bot'], 'bbox': p['bbox']}]


srv.ask = lambda *a, **k: (_ for _ in ()).throw(AssertionError('ask не должен вызываться'))

# 1. разбор предупреждений
check('U1 _unsure_from_warnings считает карты', srv._unsure_from_warnings(
    ['bottom: масть не подтверждена: Jc/Js, 8s/8d/8h']) == 2)
check('U1b без таких предупреждений — 0', srv._unsure_from_warnings(['эскалация не дала']) == 0)

# 2. лестница: первая ступень дала unsure -> эскалация, вторая ступень чистая
calls = []
p = ph(0)


def fake_whole(im, temperature=0, taken=None, model=None, timeout=240):
    calls.append('whole')
    return whole_of(p), 0.01


def fake_cons(im, taken=None, temperature=0, budget=None):
    calls.append('consensus')
    return as_result(p), 0.05, [], [], {'models': ['consensus'], 'votes': {}, 'unsure': [], 'unsure_count': 0}


def fake_crops(im, taken=None, temperature=0, deadline=None):
    calls.append('crops')
    return as_result(p), 0.3, []


def fake_verify(im, pls, result, deck_limit, taken=None, farm=None, deadline=None):
    return result, 0.02, ['bottom: масть не подтверждена: Jc/Js'], []


orig = (srv._whole_players, srv._consensus_round, srv._recognize_crops,
        srv._verify_suits, srv._farm_players)
srv._whole_players, srv._consensus_round, srv._recognize_crops = fake_whole, fake_cons, fake_crops
srv._verify_suits = fake_verify
srv._farm_players = lambda im, taken=None, timeout=None: (_ for _ in ()).throw(RuntimeError('нет фермы'))
prog = []
try:
    res = srv.recognize(jpeg(), progress=prog.append)
finally:
    (srv._whole_players, srv._consensus_round, srv._recognize_crops,
     srv._verify_suits, srv._farm_players) = orig

check('U2 unsure на whole -> эскалация (tries=2, path consensus)',
      res.get('tries') == 2 and res.get('path') == 'consensus', res.get('tries'))
check('U2b первая ступень помечена problems с числом',
      (res['attempts'][0].get('result') == 'problems' and res['attempts'][0].get('problems') == 1),
      res.get('attempts'))
check('U2c ступени: whole -> consensus', calls == ['whole', 'consensus'], calls)
check('U2d предупреждение о масти осталось в ответе',
      any('масть не подтверждена' in w for w in res.get('warnings') or []), res.get('warnings'))

# 3. если и консилиум не помог — отдаётся лучшее, предупреждение об эскалации
calls2 = []
srv._whole_players = lambda im, temperature=0, taken=None, model=None, timeout=240: (calls2.append('whole'), (whole_of(p), 0.01))[1]
srv._consensus_round = lambda im, taken=None, temperature=0, budget=None: (calls2.append('consensus'),
                                                               (as_result(p), 0.05, [], [], {'unsure_count': 1}))[1]
srv._recognize_crops = fake_crops
srv._verify_suits = fake_verify
srv._farm_players = lambda im, taken=None, timeout=None: (_ for _ in ()).throw(RuntimeError('нет фермы'))
try:
    res2 = srv.recognize(jpeg())
finally:
    (srv._whole_players, srv._consensus_round, srv._recognize_crops,
     srv._verify_suits, srv._farm_players) = orig
check('U3 лестница дошла до кропов и там положительный результат',
      calls2 == ['whole', 'consensus'] and res2.get('tries') == 3
      and res2.get('path') == 'crops'
      and res2['attempts'][-1].get('result') == 'ok', (calls2, res2.get('attempts')))

print('── ИТОГО: %d провалов' % len(fails))
raise SystemExit(1 if fails else 0)
