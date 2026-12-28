#!/usr/bin/env python3
# Стенд для правки засчитанного раунда (recognizer/server.py):
#   /api/deal/edit, /api/deal/close, белый список /api/state при правке.
# Запуск: python3 tests/test_deal_edit.py   (нужно: python3 с stdlib)
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, urllib.request, urllib.error

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDIR = tempfile.mkdtemp(prefix='ofc-deal-edit-test-')
PORT = 8198
BASE = 'http://127.0.0.1:%d' % PORT

def th(tok): return hashlib.sha256(tok.encode()).hexdigest()
blank = lambda: {'top': [], 'mid': [], 'bot': []}

RANKS = '23456789TJQKA'
SUITS = 'SHDC'
deck = [r + s for s in SUITS for r in RANKS]

def full_hands(offset=0):
    out = []
    for i in range(4):
        c = deck[offset + i * 13: offset + (i + 1) * 13]
        out.append({'top': c[:3], 'mid': c[3:8], 'bot': c[8:13]})
    return out

hands0 = full_hands(0)
deal0 = {'id': 101, 'hands': json.loads(json.dumps(hands0)),
         'scores': [0, 0, 0, 0], 'fantasy': [False] * 4, 'fixes': [], 'manual': False}

state = {
    'seats': 4, 'host': 0,
    'names': ['A', 'B', 'C', 'D'],
    'profiles': [{'photo': '', 'tg': ''} for _ in range(4)],
    'cur': {'hands': [blank() for _ in range(4)], 'active': 0, 'line': 'top',
            'fixes': [], 'disputed': 0, 'dealId': 101, 'dealClosed': True, 'editingId': 0},
    'deals': [json.loads(json.dumps(deal0))], 'closed': [], 'bench': [],
    'startedAt': None, 'tgChat': '', 'fiftyAlerted': False,
}
with open(os.path.join(SDIR, 'ofc-state.json'), 'w') as f:
    json.dump({'rev': 1, 'state': state}, f)
devices = {'devices': [
    {'id': 'dev0', 'th': th('tok0'), 'player': 0, 'label': 'host', 'status': 'active', 'created': 1, 'last': 1},
    {'id': 'dev1', 'th': th('tok1'), 'player': 1, 'label': 'B', 'status': 'active', 'created': 1, 'last': 1},
    {'id': 'dev9', 'th': th('tok9'), 'player': None, 'label': 'guest', 'status': 'active', 'created': 1, 'last': 1},
], 'invites': [], 'pin_sha': hashlib.sha256('ofc-pin:123456'.encode()).hexdigest()}
with open(os.path.join(SDIR, 'ofc-devices.json'), 'w') as f:
    json.dump(devices, f)

proc = subprocess.Popen([sys.executable, os.path.join(REPO, 'recognizer', 'server.py'), str(PORT)],
                        env={**os.environ, 'OFC_STATE_DIR': SDIR},
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def req(method, path, tok=None, body=None):
    h = {}
    if tok: h['Cookie'] = 'ofc_sess=' + tok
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

for _ in range(50):
    try:
        req('GET', '/api/health'); break
    except Exception: time.sleep(0.1)

# T1: игрок 1 открывает раунд для правки
st, d = req('POST', '/api/deal/edit', 'tok1', {'deal_id': 101})
check('T1 edit игроком 1 -> 200, editingId=101',
      st == 200 and d.get('ok') and d['state']['cur'].get('editingId') == 101
      and d['state']['cur'].get('dealClosed') is False
      and d['state']['cur']['hands'] == hands0, (st, d))
rev = d.get('rev')

# T2: игрок 1 меняет свою карту (AS -> 2S) и обновляет запись раунда на лету
s = json.loads(json.dumps(d['state']))
new_hands = json.loads(json.dumps(hands0))
old_card = new_hands[1]['top'][0]
new_card = '2S' if old_card != '2S' else '3S'
new_hands[1]['top'][0] = new_card
s['cur']['hands'][1] = new_hands[1]
s['cur']['fixes'] = [{'who': 1, 'line': 'top', 'from': old_card, 'to': new_card}]
s['deals'][0]['hands'] = new_hands
s['deals'][0]['scores'] = [0, 7, -3, -4]
s['deals'][0]['fixes'] = s['cur']['fixes']
st, d = req('POST', '/api/state', 'tok1', {'rev': rev, 'state': s})
check('T2 правка руки + запись раунда игроком -> 200', st == 200, (st, d))
rev = d.get('rev')

# T3: игрок не может добавить запись в серию
st, d0 = req('GET', '/api/state', 'tok1')
s = json.loads(json.dumps(d0['state']))
extra = json.loads(json.dumps(s['deals'][0])); extra['id'] = 102
s['deals'].append(extra)
st, d = req('POST', '/api/state', 'tok1', {'rev': d0['rev'], 'state': s})
check('T3 новая запись deals игроком -> 403', st == 403, (st, d))

# T4: запись с руками, не совпадающими со столом, не принимается
s = json.loads(json.dumps(d0['state']))
s['deals'][0]['hands'][1]['top'][0] = 'KS' if new_card != 'KS' else 'QS'
st, d = req('POST', '/api/state', 'tok1', {'rev': d0['rev'], 'state': s})
check('T4 запись с чужими руками -> 403', st == 403, (st, d))

# T5: закончить правку (игроком) -> стол чист, раунд закрыт, editingId=0
st, d = req('POST', '/api/deal/close', 'tok1', {})
check('T5 close игроком -> 200, editingId=0, dealClosed=True, стол пуст',
      st == 200 and d['state']['cur'].get('editingId') == 0
      and d['state']['cur'].get('dealClosed') is True
      and d['state']['cur'].get('dealId') == 101
      and all(not (h['top'] or h['mid'] or h['bot']) for h in d['state']['cur']['hands']), (st, d))
check('T5b запись сохранила правку', d['state']['deals'][0]['hands'] == new_hands, d['state']['deals'][0]['hands'][1])

# T6: раунд ещё можно править (новый не начат)
st, d = req('POST', '/api/deal/edit', 'tok1', {})
check('T6 повторно edit -> 200', st == 200 and d['state']['cur'].get('editingId') == 101, (st, d))
rev = d.get('rev')

# T6b: закончили правку, игрок начинает новый раунд (первая карта в свою руку)
st, d = req('POST', '/api/deal/close', 'tok1', {})
check('T6b close перед новым раундом -> 200', st == 200 and d['state']['cur'].get('editingId') == 0, (st, d))
rev = d.get('rev')
s = json.loads(json.dumps(d['state']))
s['cur']['hands'][1]['top'] = ['9c']
s['cur']['dealClosed'] = False
s['cur']['dealId'] = 0
st, d = req('POST', '/api/state', 'tok1', {'rev': rev, 'state': s})
check('T6c не-ведущий начинает новый раунд -> 200', st == 200, (st, d))
rev = d.get('rev')
st, d0 = req('GET', '/api/state', 'tok1')
check('T6d новый раунд: dealClosed=False, dealId=0',
      d0['state']['cur'].get('dealClosed') is False and d0['state']['cur'].get('dealId') == 0, d0['state']['cur'])

# T7: начат новый раунд -> edit и close закрыты
st, d = req('POST', '/api/deal/edit', 'tok1', {})
check('T7b edit при начатом новом раунде -> 409', st == 409, (st, d))
st, d = req('POST', '/api/deal/close', 'tok1', {})
check('T7c close без правки -> 409', st == 409, (st, d))

# T8: серия закрыта (deals пуст) -> edit 409
st, d0 = req('GET', '/api/state', 'tok0')
s = json.loads(json.dumps(d0['state']))
s['deals'] = []
s['cur']['hands'] = [blank() for _ in range(4)]
s['cur']['dealClosed'] = False; s['cur']['dealId'] = 0; s['cur']['editingId'] = 0
st, d = req('POST', '/api/state', 'tok0', {'rev': d0['rev'], 'state': s})
check('T8a ведущий закрыл серию -> 200', st == 200, (st, d))
st, d = req('POST', '/api/deal/edit', 'tok1', {})
check('T8b edit при закрытой серии -> 409', st == 409, (st, d))

# T9: гость -> 403
st, d = req('POST', '/api/deal/edit', 'tok9', {})
check('T9 гость edit -> 403', st == 403, (st, d))

proc.terminate()
try: proc.wait(timeout=5)
except Exception: proc.kill()
shutil.rmtree(SDIR, ignore_errors=True)
print('── ИТОГО: %d провалов' % len(fails))
for f_ in fails: print('  FAIL:', f_)
sys.exit(1 if fails else 0)
