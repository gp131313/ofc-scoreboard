#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тест фиксации проблемных распознаваний: чистое фото не сохраняется,
проблемное (предупреждения/эскалация/ошибка) — в PROBLEM_DIR (.jpg + .json).
Запуск: python3 tests/test_problem.py"""
import importlib.util, json, os, sys, tempfile

SDIR = tempfile.mkdtemp(prefix='ofc-prob-state-')
PDIR = tempfile.mkdtemp(prefix='ofc-prob-photos-')
os.environ['OFC_STATE_DIR'] = SDIR
os.environ['OFC_PROBLEM_DIR'] = PDIR
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('ofcserver', os.path.join(ROOT, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

fails = []


def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' | ' + str(extra)) if extra and not cond else ''))
    if not cond:
        fails.append(name)


JPG = b'\xff\xd8\xff\xe0' + b'x' * 50

clean = {'ok': True, 'warnings': [], 'tries': 1}
r = srv._save_problem_photo(JPG, clean, 'recognize')
check('P1 чистое распознавание не сохраняется', r is None and not os.listdir(PDIR), (r, os.listdir(PDIR)))

warn = {'ok': True, 'warnings': ['bottom: масть не подтверждена: Js/Jc'], 'tries': 1,
        'path': 'whole', 'seconds': 12.0, 'cost': 0.4, 'model': 'Gemini 3.1 Flash Lite'}
r = srv._save_problem_photo(JPG, warn, 'recognize')
files = os.listdir(PDIR)
meta = {}
if r and os.path.exists(os.path.join(PDIR, r[:-4] + '.json')):
    meta = json.load(open(os.path.join(PDIR, r[:-4] + '.json'), encoding='utf-8'))
check('P2 предупреждение → сохранены .jpg и .json с деталями',
      bool(r) and r.endswith('.jpg') and r in files and meta.get('warnings') == warn['warnings']
      and meta.get('tries') == 1 and meta.get('kind') == 'recognize', (r, files, meta))

esc = {'ok': True, 'warnings': [], 'tries': 3}
r2 = srv._save_problem_photo(JPG, esc, 'recognize')
check('P3 эскалация (tries>1) без предупреждений тоже сохраняется', bool(r2), r2)

r3 = srv._save_problem_photo(JPG, None, 'error', alt=JPG)
alt_ok = bool(r3) and os.path.exists(os.path.join(PDIR, r3[:-4] + '-alt.jpg'))
check('P4 ошибка + второй кадр (-alt.jpg)', alt_ok and (meta.get('alt') is None), r3)

srv.PROBLEM_MAX = 2
srv._save_problem_photo(JPG, warn, 'recognize')
jpgs = [x for x in os.listdir(PDIR) if x.endswith('.jpg') and not x.endswith('-alt.jpg')]
check('P5 чистка старых: осталось не больше PROBLEM_MAX', len(jpgs) <= 2, jpgs)

print('── ИТОГО: %d провалов' % len(fails))
sys.exit(1 if fails else 0)
