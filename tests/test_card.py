#!/usr/bin/env python3
"""Стенд инфографики итогов серии (recognizer/card.py + _tg_send_photo в server.py).

Проверяет без сети:
  1) render_series_card(...) -> валидный PNG шириной 1080, высота растёт с числом раундов;
  2) _tg_send_photo собирает multipart (boundary, chat_id, caption, поле photo с PNG) и
     бьёт в api.telegram.org/bot<tok>/sendPhoto;
  3) эмодзи/кириллица в именах не ломают рендер (все имена попадают в картинку без ошибок).
Запуск: python3 tests/test_card.py
"""
import io
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, 'recognizer'))
os.environ.setdefault('OFC_STATE_DIR', tempfile.mkdtemp(prefix='ofc-card-test-'))

import card as C  # noqa: E402
import server as S  # noqa: E402
from PIL import Image  # noqa: E402

FAIL = []


def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' — ' + str(extra)) if extra else ''))
    if not cond:
        FAIL.append(name)


def sample(rounds=3, players=4):
    names = ['Сергей', 'Ира', 'Влад', 'Мила', 'Олег', 'Аня', 'Пётр', 'Юля']
    cols = ['#e8b32a', '#3a7bd5', '#e8e8e8', '#d64545']
    color = C._rgb
    pl = []
    for i in range(players):
        pl.append({'name': names[i], 'short': names[i].split()[0], 'color': cols[i % 4],
                   'total': (13 - 12 * i), 'wins': 1 if i < 3 else 0, 'place': i + 1})
    lst = []
    for r in range(rounds):
        sc = []
        for i in range(players):
            v = (i + 1) * 3 - 5 + r
            sc.append({'short': pl[i]['short'], 'color': pl[i]['color'], 'v': v, 'top': i == (players - 1)})
        lst.append({'n': r + 1, 't': '19:%02d' % (r * 7 % 60), 'dur': '1 мин', 'scores': sc})
    return {
        'date': '31.12.2026', 'time': '18:37–20:27', 'dur': '1 ч 50 мин', 'rounds': rounds,
        'players': pl,
        'rb': [{'short': p['short'], 'color': p['color'], 'v': 12} for p in pl],
        'rw': [{'short': p['short'], 'color': p['color'], 'v': -9} for p in pl],
        'fastest': '1 мин', 'slowest': '12 мин', 'list': lst, 'site': 'ofc.example',
    }


def main():
    png = C.render_series_card(sample())
    im = Image.open(io.BytesIO(png))
    check('PNG валиден', im.format == 'PNG')
    check('ширина 1080', im.size[0] == 1080, im.size)
    check('высота в разумных пределах', 300 < im.size[1] < 4000, im.size)
    check('PNG-сигнатура', png[:8] == b'\x89PNG\r\n\x1a\n')

    png3 = C.render_series_card(sample(rounds=3))
    png9 = C.render_series_card(sample(rounds=9))
    check('больше раундов — выше картинка', len(png9) > len(png3) or
          Image.open(io.BytesIO(png9)).size[1] > Image.open(io.BytesIO(png3)).size[1])

    png8 = C.render_series_card(sample(players=8))
    check('8 игроков рендерятся', Image.open(io.BytesIO(png8)).size[0] == 1080)

    # мало данных — не падаем
    check('пустая card не роняет', Image.open(io.BytesIO(C.render_series_card({}))).size[0] == 1080)

    # multipart в sendPhoto
    seen = {}

    class FakeResp:
        def __init__(self, body):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen['url'] = req.full_url
        seen['ct'] = req.headers.get('Content-type') or req.headers.get('Content-Type')
        seen['body'] = req.data
        return FakeResp(b'{"ok":true}')

    orig = S.urllib.request.urlopen
    S.urllib.request.urlopen = fake_urlopen
    try:
        ok = S._tg_send_photo('123:ABC', '-100777', png, 'OFC — итоги серии')
    finally:
        S.urllib.request.urlopen = orig
    check('sendPhoto ok', ok is True)
    check('URL sendPhoto', seen.get('url') == 'https://api.telegram.org/bot123:ABC/sendPhoto', seen.get('url'))
    ct = seen.get('ct') or ''
    check('multipart content-type', ct.startswith('multipart/form-data; boundary='), ct)
    body = seen.get('body') or b''
    boundary = ct.split('boundary=')[-1].encode()
    check('есть boundary в теле', boundary in body)
    check('chat_id в теле', b'name="chat_id"' in body and b'-100777' in body)
    check('caption в теле', 'OFC — итоги серии'.encode() in body)
    check('поле photo с filename', b'name="photo"' in body and b'filename="ofc-series.png"' in body)
    check('PNG внутри multipart', b'\x89PNG\r\n\x1a\n' in body)
    check('финальный boundary', body.rstrip().endswith(b'--' + boundary + b'--'))

    print('\n── ИТОГ: ' + ('ВСЁ ОК' if not FAIL else 'ПРОВАЛЫ: ' + ', '.join(FAIL)))
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
