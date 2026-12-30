#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тесты ask(): отключение мышления haiku и понятная ошибка при пустом ответе.
Запуск: python3 tests/test_ask.py"""
import importlib.util, io, json, os, sys, tempfile

os.environ.setdefault('OFC_STATE_DIR', tempfile.mkdtemp(prefix='ofc-test-'))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('ofcserver', os.path.join(ROOT, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

fails = 0


def check(name, ok, detail=None):
    global fails
    print(('PASS ' if ok else 'FAIL ') + name, '' if ok else detail)
    if not ok:
        fails += 1


class Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(bodies, reply):
    """Подменяет urllib.request.urlopen: пишет body запроса, отвечает reply (dict)."""
    def _u(req, timeout=None):
        bodies.append(json.loads(req.data.decode()))
        return Resp(reply)
    return _u


srv.api_key = lambda: 'test-key'          # ключ в тесте не нужен

# A: haiku (вторая ступень) -> в теле reasoning.enabled = false; ответ читается
bodies = []
srv.urllib.request.urlopen = fake_urlopen(bodies, {
    'choices': [{'message': {'content': '{"players": []}'}, 'finish_reason': 'stop'}],
    'usage': {'cost': 0.03, 'completion_tokens': 20}})
txt, cost = srv.ask([{'type': 'text', 'text': 'x'}], model=srv.MODEL_ALT)
check('A1 haiku: reasoning.enabled=false в запросе',
      bodies and bodies[0].get('reasoning') == {'enabled': False}, bodies)
check('A2 ответ и стоимость вернулись', txt == '{"players": []}' and cost == 0.03, (txt, cost))

# B: gemini (первая ступень) -> параметра reasoning нет
bodies = []
srv.urllib.request.urlopen = fake_urlopen(bodies, {
    'choices': [{'message': {'content': '{"players": []}'}, 'finish_reason': 'stop'}],
    'usage': {'cost': 0.2}})
srv.ask([{'type': 'text', 'text': 'x'}], model=srv.MODEL)
check('B1 gemini: reasoning не передаётся', 'reasoning' not in bodies[0], bodies)
bodies = []
srv.urllib.request.urlopen = fake_urlopen(bodies, {
    'choices': [{'message': {'content': '{"players": []}'}, 'finish_reason': 'stop'}],
    'usage': {'cost': 0.6}})
srv.ask([{'type': 'text', 'text': 'x'}], model=srv.MODEL_PRO)
check('B2 pro: reasoning не передаётся', 'reasoning' not in bodies[0], bodies)

# C: пустой content (finish_reason=length) -> ValueError с причиной, а не «нет JSON»
bodies = []
srv.urllib.request.urlopen = fake_urlopen(bodies, {
    'choices': [{'message': {'content': '', 'refusal': None}, 'finish_reason': 'length'}],
    'usage': {'cost': 0.5, 'completion_tokens': 8000}})
try:
    srv.ask([{'type': 'text', 'text': 'x'}], max_tokens=8000, model=srv.MODEL)
    check('C1 пустой ответ -> ошибка', False, 'исключения не было')
except ValueError as e:
    check('C1 пустой ответ -> ошибка с finish_reason=length',
          'пустой ответ' in str(e) and 'length' in str(e), str(e))

# D: отказ модели -> в тексте ошибки «отказ»
bodies = []
srv.urllib.request.urlopen = fake_urlopen(bodies, {
    'choices': [{'message': {'content': '', 'refusal': 'не могу'}, 'finish_reason': 'stop'}],
    'usage': {'cost': 0.1}})
try:
    srv.ask([{'type': 'text', 'text': 'x'}], model=srv.MODEL)
    check('D1 отказ -> ошибка', False, 'исключения не было')
except ValueError as e:
    check('D1 отказ -> в ошибке «отказ»', 'отказ' in str(e), str(e))

# E: reasoning_content как fallback остаётся рабочим
bodies = []
srv.urllib.request.urlopen = fake_urlopen(bodies, {
    'choices': [{'message': {'content': None, 'reasoning_content': '{"players": []}'},
                 'finish_reason': 'stop'}],
    'usage': {'cost': 0.1}})
txt, _ = srv.ask([{'type': 'text', 'text': 'x'}], model=srv.MODEL)
check('E1 reasoning_content fallback', txt == '{"players": []}', txt)

# F: маршруты по моделям не задеты: haiku (MODEL_ALT) в REASONING_OFF, остальные нет
check('F1 REASONING_OFF только для haiku', set(srv.REASONING_OFF) == {srv.MODEL_ALT}, srv.REASONING_OFF)

# G: timeout — общий лимит на ответ, а не только на чтение сокета; без ретраев
import time


slow_calls = []


def slow_urlopen(req, timeout=None):
    slow_calls.append(1)
    time.sleep(4)
    return Resp({'choices': [{'message': {'content': '{"players": []}'}}]})


saved_open = srv.urllib.request.urlopen
srv.urllib.request.urlopen = slow_urlopen
t_g = time.time()
try:
    srv.ask([{'type': 'text', 'text': 'x'}], timeout=0.5, model=srv.MODEL)
    check('G1 медленный ответ -> TimeoutError', False, 'исключения не было')
except TimeoutError as e:
    el = time.time() - t_g
    check('G1 медленный ответ -> TimeoutError не позже timeout, одна попытка (без ретраев)',
          el < 1.5 and len(slow_calls) == 1, '%.1f с, попыток %d, %s' % (el, len(slow_calls), e))
finally:
    srv.urllib.request.urlopen = saved_open

print('── ИТОГО: %d провалов' % fails)
sys.exit(1 if fails else 0)
