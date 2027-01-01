#!/usr/bin/env python3
# Стенд для фиксов критической шестёрки (recognizer/server.py).
# Поднимает сервер на 8199 с изолированным OFC_STATE_DIR и гоняет HTTP-сценарии.
# Запуск: python3 tests/test_server_fixes.py   (нужно: python3 с stdlib)
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, urllib.request, urllib.error

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDIR = tempfile.mkdtemp(prefix='ofc-fix-test-')
PORT = 8199
BASE = 'http://127.0.0.1:%d' % PORT

def th(tok): return hashlib.sha256(tok.encode()).hexdigest()

# ── подготовить состояние ──
blank = {'top': [], 'mid': [], 'bot': []}
state = {
    'seats': 4, 'host': 0,
    'names': ['A', 'B', 'C', 'D'],
    'profiles': [{'photo': '', 'tg': ''} for _ in range(4)],
    'cur': {'hands': [dict(blank) for _ in range(4)], 'active': 0, 'line': 'top',
            'fixes': [], 'disputed': 0, 'dealId': 0, 'dealClosed': False},
    'deals': [], 'closed': [], 'bench': [], 'startedAt': None, 'tgChat': '', 'fiftyAlerted': False,
    'game': 'ofc', 'roster': [],
}
with open(os.path.join(SDIR, 'ofc-state.json'), 'w') as f:
    json.dump({'rev': 1, 'state': state}, f)
devices = {'devices': [
    {'id': 'dev0', 'th': th('tok0'), 'player': 0, 'label': 'host', 'status': 'active', 'created': 1, 'last': 1},
    {'id': 'dev1', 'th': th('tok1'), 'player': 1, 'label': 'B', 'status': 'active', 'created': 1, 'last': 1},
    {'id': 'dev5', 'th': th('tok5'), 'player': 5, 'label': 'away', 'status': 'active', 'created': 1, 'last': 1},
], 'invites': [], 'pin_sha': hashlib.sha256('ofc-pin:123456'.encode()).hexdigest()}
with open(os.path.join(SDIR, 'ofc-devices.json'), 'w') as f:
    json.dump(devices, f)

proc = subprocess.Popen([sys.executable, os.path.join(REPO, 'recognizer', 'server.py'), str(PORT)],
                        env={**os.environ, 'OFC_STATE_DIR': SDIR},
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def req(method, path, tok=None, body=None, headers=None, ip=None):
    h = headers or {}
    if tok: h['Cookie'] = 'ofc_sess=' + tok
    if ip: h['X-Real-IP'] = ip
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={**h, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

fails = []
def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' | ' + str(extra)) if extra and not cond else ''))
    if not cond: fails.append(name)

# ждём health
for _ in range(50):
    try:
        req('GET', '/api/health'); break
    except Exception: time.sleep(0.1)

# T1: игрок читает state
st, d = req('GET', '/api/state', 'tok1')
check('T1 GET /api/state игрок 200', st == 200 and d.get('ok'))

# T2: не-ведущий не может закрыть раунд (cur.dealClosed)
s2 = json.loads(json.dumps(state)); s2['cur']['dealClosed'] = True
st, d = req('POST', '/api/state', 'tok1', {'rev': 1, 'state': s2})
check('T2 не-ведущий dealClosed -> 403', st == 403, (st, d))

# T3: не-ведущий меняет свою руку -> 200
s3 = json.loads(json.dumps(state)); s3['cur']['hands'][1]['top'] = ['AS', 'KH', 'QD']
st, d = req('POST', '/api/state', 'tok1', {'rev': 1, 'state': s3})
check('T3 своя рука -> 200, rev=2', st == 200 and d.get('rev') == 2, (st, d))

# T4: не-ведущий не может ставить disputed
s4 = json.loads(json.dumps(state)); s4['cur']['disputed'] = 123
st, d = req('POST', '/api/state', 'tok1', {'rev': 2, 'state': s4})
check('T4 не-ведущий disputed -> 403', st == 403, (st, d))

# T4b/T4c: формат серии (game) и участники (roster) — только ведущий
s4b = json.loads(json.dumps(state)); s4b['game'] = 'pineapple'
st, d = req('POST', '/api/state', 'tok1', {'rev': 2, 'state': s4b})
check('T4b не-ведущий game -> 403', st == 403, (st, d))
s4c = json.loads(json.dumps(state)); s4c['roster'] = [0, 1]
st, d = req('POST', '/api/state', 'tok1', {'rev': 2, 'state': s4c})
check('T4c не-ведущий roster -> 403', st == 403, (st, d))

# T5: не-ведущий не может добавить новое top-level поле
s5 = json.loads(json.dumps(state)); s5['foo'] = 'bar'
st, d = req('POST', '/api/state', 'tok1', {'rev': 2, 'state': s5})
check('T5 новое поле -> 403', st == 403, (st, d))

# T6: не-ведущий не может менять чужую руку
s6 = json.loads(json.dumps(state)); s6['cur']['hands'][2]['top'] = ['2C']
st, d = req('POST', '/api/state', 'tok1', {'rev': 2, 'state': s6})
check('T6 чужая рука -> 403', st == 403, (st, d))

# T7: ведущий может закрыть раунд
s7 = json.loads(json.dumps(state)); s7['cur']['dealClosed'] = True; s7['cur']['dealId'] = 777
st, d = req('POST', '/api/state', 'tok0', {'rev': 2, 'state': s7})
check('T7 ведущий dealClosed -> 200', st == 200 and d.get('rev') == 3, (st, d))

# T8: swap с участием ведущего — host «едет» за устройством
st, d = req('POST', '/api/swap', 'tok0', {'a': 0, 'b': 2})
check('T8 swap(host) 200, host=2', st == 200 and d.get('host') == 2, (st, d))
st, d = req('GET', '/api/state', 'tok1')
check('T8b GET state host==2, rev=4', d.get('state', {}).get('host') == 2 and d.get('rev') == 4, d)

# T9: swap a==b -> 400
st, d = req('POST', '/api/swap', 'tok0', {'a': 1, 'b': 1})
check('T9 swap a==b -> 400', st == 400, (st, d))

# T10: away-устройство (player=5 при seats=4)
st, d = req('GET', '/api/state', 'tok5')
check('T10 away -> 403 away:true', st == 403 and d.get('away') is True, (st, d))

# T11: ПИН — троттл по X-Real-IP (5 неудач -> пауза)
for i in range(5):
    req('POST', '/api/pin', None, {'pin': '0000'}, ip='9.9.9.9')
st, d = req('POST', '/api/pin', None, {'pin': '0000'}, ip='9.9.9.9')
check('T11 pin 5x неверно -> 6-й пауза', st == 403 and d.get('wait', 0) > 0, (st, d))
st, d = req('POST', '/api/pin', None, {'pin': '123456'}, ip='8.8.8.8')
check('T11b другой IP верный пин -> 200', st == 200 and d.get('ok'), (st, d))

# T12: глобальный лимит (40 неудач с разных IP -> пауза для всех)
for i in range(40):
    req('POST', '/api/pin', None, {'pin': '0000'}, ip='10.0.0.%d' % (i + 1))
st, d = req('POST', '/api/pin', None, {'pin': '0000'}, ip='10.0.1.1')
check('T12 глобальная пауза после 40', st == 403 and d.get('wait', 0) > 0, (st, d))

# T13: хвост засчитанного раунда не должен всплывать на столе.
# Устройство отставшего игрока присылает снимок с dealClosed=false и своей рукой
# ТОЛЬКО ЧТО засчитанного раунда (гонка после 409) — сервер обязан отказать.
OLD_HANDS = [
    {'top': ['2s', '3s', '4s'], 'mid': ['5s', '6s', '7s', '8s', '9s'], 'bot': ['Ts', 'Js', 'Qs', 'Ks', 'As']},
    {'top': ['2h', '3h', '4h'], 'mid': ['5h', '6h', '7h', '8h', '9h'], 'bot': ['Th', 'Jh', 'Qh', 'Kh', 'Ah']},
    {'top': ['2d', '3d', '4d'], 'mid': ['5d', '6d', '7d', '8d', '9d'], 'bot': ['Td', 'Jd', 'Qd', 'Kd', 'Ad']},
    {'top': ['2c', '3c', '4c'], 'mid': ['5c', '6c', '7c', '8c', '9c'], 'bot': ['Tc', 'Jc', 'Qc', 'Kc', 'Ac']},
]
st, d = req('GET', '/api/state', 'tok0')
rev = d['rev']
s13 = json.loads(json.dumps(d['state']))
s13['deals'] = [{'id': 555, 'hands': json.loads(json.dumps(OLD_HANDS)), 'scores': [0, 0, 0, 0],
                 'manual': False, 'fixes': []}]
s13['cur']['hands'] = [dict(blank) for _ in range(4)]
s13['cur']['dealClosed'] = True; s13['cur']['dealId'] = 555; s13['cur']['editingId'] = 0
st, d = req('POST', '/api/state', 'tok0', {'rev': rev, 'state': s13})
check('T13a ведущий: раунд 555 засчитан, стол пуст -> 200', st == 200, (st, d))
rev = d['rev']
# игрок 1 присылает свою руку из записи 555 как «новый раунд»
s13b = json.loads(json.dumps(s13))
s13b['cur']['dealClosed'] = False; s13b['cur']['dealId'] = 0
s13b['cur']['hands'][1] = json.loads(json.dumps(OLD_HANDS[1]))
st, d = req('POST', '/api/state', 'tok1', {'rev': rev, 'state': s13b})
check('T13b старый расклад как новый раунд -> 403', st == 403, (st, d))
st, d = req('GET', '/api/state', 'tok1')
check('T13c стол всё ещё пуст, раунд засчитан',
      d['state']['cur']['dealClosed'] is True and all(
          not (h.get('top') or h.get('mid') or h.get('bot')) for h in d['state']['cur']['hands']), d['state']['cur'])
# с засчитанным раундом непустая рука запрещена и без снятия dealClosed
s13c = json.loads(json.dumps(d['state']))
s13c['cur']['hands'][1] = {'top': ['9c'], 'mid': [], 'bot': []}
st, d = req('POST', '/api/state', 'tok1', {'rev': d['rev'], 'state': s13c})
check('T13d непустая рука при dealClosed=true -> 403', st == 403, (st, d))
# настоящее начало нового раунда (рука не из записи) — как и раньше
s13d = json.loads(json.dumps(d['state']))
s13d['cur']['dealClosed'] = False; s13d['cur']['dealId'] = 0
s13d['cur']['hands'][1] = {'top': ['9c'], 'mid': [], 'bot': []}
st, d = req('POST', '/api/state', 'tok1', {'rev': d['rev'], 'state': s13d})
check('T13e новый раунд (новая карта) -> 200, dealClosed=false',
      st == 200, (st, d))
st, d = req('GET', '/api/state', 'tok1')
check('T13f новый раунд на сервере: dealClosed=false, dealId=0, рука на месте',
      d['state']['cur']['dealClosed'] is False and d['state']['cur']['dealId'] == 0
      and d['state']['cur']['hands'][1]['top'] == ['9c'], d['state']['cur'])

proc.terminate()
try: proc.wait(timeout=5)
except Exception: proc.kill()
shutil.rmtree(SDIR, ignore_errors=True)
print('── ИТОГО: %d провалов' % len(fails))
for f_ in fails: print('  FAIL:', f_)
sys.exit(1 if fails else 0)
