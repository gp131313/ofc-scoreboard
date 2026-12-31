#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Юнит-тесты голоса Алисы на итогах раунда и серии (без сети):
- alice_deal_phrase / alice_series_phrase: порядок по очкам, знаки, склонения
  («1 очко / 2 очка / 5 очков»), лимит длины фразы (≤ ALICE_MAX, хвост «и ещё N»), ничья;
- alice_say: тело запроса к HA (media_player.play_media, media_content_type: text,
  entity_id, Bearer-токен), обрезка текста до ALICE_MAX, выключение OFC_ALICE;
- alice_after_state_change: новая запись deals → фраза раунда, новая запись closed → фраза
  серии, правка существующей записи (тот же id) молчит, первый state молчит.
Запуск: python3 tests/test_alice.py"""
import importlib.util
import json
import os
import sys
import tempfile
import time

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


# ── 1. фраза раунда ──────────────────────────────────────────────────────────
names4 = ['Сергей', 'Влад', 'Ира', 'Мила']
t = srv.alice_deal_phrase(names4, [13, 14, -1, -26])
check('deal4', t == 'Раунд. Влад плюс 14, Сергей плюс 13, Ира минус 1, Мила минус 26', t)
check('deal4_len', len(t) <= srv.ALICE_MAX, len(t))

t0 = srv.alice_deal_phrase(['А', 'Б'], [0, -12])
check('deal_zero', t0 == 'Раунд. А ноль, Б минус 12', t0)

names8 = ['Сергей', 'Влад', 'Ира', 'Мила', 'Петр', 'Анна', 'Олег', 'Кира']
t8 = srv.alice_deal_phrase(names8, [13, 14, -1, -26, 9, 0, 5, 12])
check('deal8_len', len(t8) <= srv.ALICE_MAX, (len(t8), t8))
check('deal8_more', 'и ещё' in t8, t8)
check('deal8_empty', srv.alice_deal_phrase([], []) == '')

# ── 2. фраза серии ───────────────────────────────────────────────────────────
rec = {'names': names4, 'totals': [51, -52, -22, 23], 'rounds': 5}
t = srv.alice_series_phrase(rec)
check('series4', t == 'Серия закрыта. Победитель Сергей, 51 очко. Мила 23, Ира минус 22, Влад минус 52', t)
check('series4_len', len(t) <= srv.ALICE_MAX, len(t))

t = srv.alice_series_phrase({'names': names4, 'totals': [82, 74, 51, 12]})
check('series4_plural', t == 'Серия закрыта. Победитель Сергей, 82 очка. Влад 74, Ира 51, Мила 12', t)
check('series4_plural_len', len(t) <= srv.ALICE_MAX, t)

t = srv.alice_series_phrase({'names': ['Сергей', 'Влад'], 'totals': [11, 0]})
check('series11', t == 'Серия закрыта. Победитель Сергей, 11 очков. Влад 0', t)

t = srv.alice_series_phrase({'names': names4, 'totals': [20, 20, -5, 3]})
check('series_tie', t.startswith('Серия закрыта. Ничья: Сергей и Влад по 20 очков.'), t)
check('series_tie_rest', t.endswith('Мила 3, Ира минус 5'), t)

t8s = srv.alice_series_phrase({'names': names8, 'totals': [30, 25, 20, 15, 10, -5, -10, -20]})
check('series8_len', len(t8s) <= srv.ALICE_MAX, (len(t8s), t8s))
check('series8_more', 'и ещё' in t8s, t8s)
check('series_empty', srv.alice_series_phrase({}) == '')

# ── 3. alice_say: тело запроса к HA ──────────────────────────────────────────
tokf = tempfile.mktemp(prefix='ofc-hatok-')
with open(tokf, 'w') as f:
    f.write('SECRETTOKEN\n')
saved = (srv.ALICE_TOKEN_FILE, srv.ALICE_HA_URL, srv.ALICE_ENTITY, srv.ALICE_OFF, srv.ALICE_MAX)
srv.ALICE_TOKEN_FILE = tokf
srv.ALICE_HA_URL = 'http://ha.local:8123'
srv.ALICE_ENTITY = 'media_player.test_station'

seen = {}


class _Resp:
    def read(self):
        return b'[]'

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    seen['url'] = req.full_url
    seen['auth'] = req.headers.get('Authorization')
    seen['body'] = json.loads(req.data.decode('utf-8'))
    seen['timeout'] = timeout
    return _Resp()


saved_urlopen = srv.urllib.request.urlopen
srv.urllib.request.urlopen = fake_urlopen
ok, err = srv.alice_say('  Тест   связи  ')
check('say_ok', ok is True and err == '', (ok, err))
check('say_url', seen['url'] == 'http://ha.local:8123/api/services/media_player/play_media', seen['url'])
check('say_auth', seen['auth'] == 'Bearer SECRETTOKEN', seen['auth'])
check('say_body', seen['body'] == {'entity_id': 'media_player.test_station',
                                   'media_content_id': 'Тест связи',
                                   'media_content_type': 'text'}, seen['body'])
check('say_trim', srv.alice_say('ж' * 200)[0] and len(seen['body']['media_content_id']) == srv.ALICE_MAX,
      len(seen['body']['media_content_id']))
check('say_empty', srv.alice_say('   ') == (False, 'пустой текст'))

srv.ALICE_OFF = True
check('say_off', srv.alice_say('привет') == (False, 'голос выключен (OFC_ALICE)'))
srv.ALICE_OFF = False
srv.urllib.request.urlopen = saved_urlopen
srv.ALICE_TOKEN_FILE, srv.ALICE_HA_URL, srv.ALICE_ENTITY, srv.ALICE_OFF, srv.ALICE_MAX = saved

# ── 4. хук на изменение state ────────────────────────────────────────────────
spoken = []
saved_say = srv.alice_say
srv.alice_say = lambda text: (spoken.append(text) or True, '')

old = {'names': names4, 'deals': [{'id': 1, 'scores': [1, -1, 0, 0]}], 'closed': []}
new = {'names': names4, 'deals': [{'id': 1, 'scores': [1, -1, 0, 0]}, {'id': 2, 'scores': [5, -5, 3, -3]}],
       'closed': []}
srv.alice_after_state_change(old, new)
time.sleep(0.3)
check('hook_deal', spoken == ['Раунд. Сергей плюс 5, Ира плюс 3, Мила минус 3, Влад минус 5'], spoken)

spoken.clear()
edited = {'names': names4, 'deals': [{'id': 1, 'scores': [1, -1, 0, 0]}, {'id': 2, 'scores': [9, -9, 3, -3]}],
          'closed': []}
srv.alice_after_state_change(new, edited)
time.sleep(0.3)
check('hook_edit_silent', spoken == [], spoken)

spoken.clear()
closed_new = {'names': names4, 'deals': [], 'closed': [{'id': 7, 'names': names4, 'totals': [82, 74, 51, 12]}]}
srv.alice_after_state_change(edited, closed_new)
time.sleep(0.3)
check('hook_series', spoken == ['Серия закрыта. Победитель Сергей, 82 очка. Влад 74, Ира 51, Мила 12'], spoken)

spoken.clear()
srv.alice_after_state_change({}, new)
srv.alice_after_state_change(None, new)
time.sleep(0.3)
check('hook_first_silent', spoken == [], spoken)

spoken.clear()
srv.alice_after_state_change(closed_new, closed_new)   # запись closed уже была — не повторять
time.sleep(0.3)
check('hook_repeat_silent', spoken == [], spoken)

srv.alice_say = saved_say

print('\nPASS %d  FAIL %d' % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
