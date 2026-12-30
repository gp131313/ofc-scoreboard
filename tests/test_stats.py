#!/usr/bin/env python3
# Стенд статистики распознавания (ofc-v105):
#   журнал хранит первую модель, модель-победителя, verify_model и attempts;
#   recognize_stats() и /api/recognize/stats отдают сводку по периодам и моделям.
# Запуск: python3 tests/test_stats.py
import hashlib, importlib.util, json, os, shutil, sys, tempfile, threading, time, urllib.request, urllib.error

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDIR = tempfile.mkdtemp(prefix='ofc-stats-')
os.environ['OFC_STATE_DIR'] = SDIR
PORT = 8198
BASE = 'http://127.0.0.1:%d' % PORT

spec = importlib.util.spec_from_file_location('ofcserver', os.path.join(REPO, 'recognizer', 'server.py'))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

fails = []
def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' | ' + str(extra)) if extra and not cond else ''))
    if not cond:
        fails.append(name)

now = time.time()
def ts(ago):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now - ago))

FM = 'Gemini 3.1 Flash Lite'
HA = 'Claude Haiku 5.5'
PRO = 'Gemini 3.1 Pro (кропы)'
rows = [
    # сегодня: первая — Gemini Flash latest, чисто с первой ступени
    {'event': 'recognize', 'ts': ts(3600), 'tries': 1, 'warnings': [], 'cost': 0.42, 'seconds': 9.5,
     'first_model': FM, 'model': FM, 'models': [FM], 'verify_model': 'Gemini Flash latest',
     'attempts': [{'no': 1, 'model': FM, 'label': 'быстрый путь', 'mode': 'whole', 'result': 'ok', 'seconds': 9.5}]},
    {'event': 'recognize', 'ts': ts(3000), 'tries': 1, 'warnings': [], 'cost': 0.38, 'seconds': 8.1,
     'first_model': FM, 'model': FM},
    # сегодня: haiku первой, эскалация до pro
    {'event': 'recognize', 'ts': ts(2400), 'tries': 3, 'warnings': ['эскалация не дала чистого результата (проблем: 2)'],
     'cost': 1.2, 'seconds': 35.0, 'first_model': HA, 'model': PRO},
    {'event': 'recognize', 'ts': ts(1800), 'tries': 1, 'warnings': ['масть не подтверждена'], 'cost': 0.1,
     'seconds': 5.0, 'first_model': HA, 'model': HA},
    # 3 дня назад: старый формат (без моделей)
    {'event': 'recognize_again', 'ts': ts(3 * 86400), 'tries': 1, 'warnings': [], 'cost': 0.5, 'seconds': 12.0},
    # 10 дней назад: старый формат, эскалация
    {'event': 'recognize', 'ts': ts(10 * 86400), 'tries': 4, 'warnings': ['x'], 'cost': 2.0, 'seconds': 60.0},
    # служебное событие — не должно попасть в статистику
    {'event': 'suit_fixes', 'ts': ts(100), 'fixes': []},
]
with open(os.path.join(SDIR, 'ofc-recognize.log'), 'w', encoding='utf-8') as f:
    for r in rows:
        f.write(json.dumps(r, ensure_ascii=False) + '\n')

st = srv.recognize_stats()
check('S1 всего 6 записей, служебные отфильтрованы', st.get('log_rows') == 6 and st['all']['n'] == 6, st.get('log_rows'))
check('S2 всего: чисто с первой 3 из 6 (2 сегодня + старая recognize_again)',
      st['all']['clean1'] == 3 and st['all']['clean1_pct'] == 50.0, st['all'])
check('S3 эскалаций 2, с замечаниями 4 (today 4: 2 чистых, 1 эскалация, 2 с замечаниями)',
      st['all']['escalated'] == 2 and st['today']['n'] == 4 and st['today']['escalated'] == 1
      and st['today']['warned'] == 2, (st['all'], st['today']))
check('S4 за 7 дней 5 записей (10-дневная отсечена)', st['week']['n'] == 5, st['week'])
bf = st['by_first_model']
check('S5 разбивка по первой модели: FM 2/2 чистых, haiku 2/0, старые «не записано» 2',
      bf.get(FM, {}).get('n') == 2 and bf[FM]['clean1'] == 2
      and bf.get(HA, {}).get('n') == 2 and bf[HA]['clean1'] == 0
      and bf.get('не записано', {}).get('n') == 2, bf)
bw = st['by_win_model']
check('S6 разбивка по модели-победителю: pro 1, FM 2, haiku 1 (старые не учтены)',
      bw.get(PRO, {}).get('n') == 1 and bw.get(FM, {}).get('n') == 2
      and bw.get(HA, {}).get('n') == 1 and 'не записано' not in bw, bw)
check('S7 лестница в ответе: 4 ступени, первая — одна Gemini Flash (whole), вторая — консилиум',
      len(st['ladder_alt']) == 4 and st['ladder_alt'][0]['model'] == FM
      and st['ladder_alt'][1]['model'] == srv.CONSENSUS_TITLE
      and st['first_model_now'] == FM and st['verify_now'] == srv.MODEL_TITLES.get(srv.MODEL_VERIFY)
      and st.get('consensus_models') == ['Gemini 3.1 Flash Lite', 'Gemini Flash latest', 'Qwen 3.8 Flash'],
      (st.get('ladder_alt'), st.get('consensus_models')))
check('S8 средняя цена и время считаются', st['today']['avg_cost'] == 0.53 and st['today']['avg_seconds'] == 14.4,
      st['today'])
check('S9 _recog_trace достаёт только поля следа',
      set(srv._recog_trace({'first_model': FM, 'model': FM, 'models': [FM], 'verify_model': 'v',
                            'consensus': {'models': [FM]}, 'attempts': [], 'ok': True}).keys()) ==
      {'first_model', 'model', 'models', 'verify_model', 'consensus', 'attempts'})

# ── HTTP: /api/recognize/stats ──
th = lambda t: hashlib.sha256(t.encode()).hexdigest()
devs = {'devices': [
    {'id': 'd1', 'th': th('tok1'), 'player': 0, 'label': 'p0', 'status': 'active', 'created': 1, 'last': 1},
], 'invites': [], 'pin_sha': hashlib.sha256(b'ofc-pin:123456').hexdigest()}
json.dump(devs, open(os.path.join(SDIR, 'ofc-devices.json'), 'w'))
httpd = srv.ThreadingHTTPServer(('127.0.0.1', PORT), srv.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()

def req(path, tok=None):
    h = {'Cookie': 'ofc_sess=' + tok} if tok else {}
    r = urllib.request.Request(BASE + path, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

code, d = req('/api/recognize/stats', 'tok1')
check('S10 HTTP stats с токеном: 200, today.n=4', code == 200 and d.get('ok') is True
      and (d.get('today') or {}).get('n') == 4, (code, d))
code, d = req('/api/recognize/stats', None)
check('S11 HTTP stats без токена: 401', code == 401, (code, d))

httpd.shutdown()
shutil.rmtree(SDIR, ignore_errors=True)
print('── ИТОГО: %d провалов' % len(fails))
for f in fails:
    print('  FAIL:', f)
sys.exit(1 if fails else 0)
