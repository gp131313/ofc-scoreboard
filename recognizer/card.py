"""Инфографика итогов серии OFC для Telegram (PNG через Pillow).

render_series_card(card) -> bytes PNG.

card (приходит с клиента, см. seriesCard() в index.html):
  {
    "date": "31.12.2026", "time": "18:37–20:27", "dur": "1 ч 50 мин",
    "rounds": 3,
    "players": [ {"name": "Сергей", "short": "Сергей", "color": "#e8b32a",
                  "total": 13, "wins": 1, "place": 1, "best": 12, "worst": -8}, ... ],
    "list": [ {"t": "20:15", "dur": "5 мин", "scores": [ {"short": "Сергей", "color": "#e8b32a", "v": 12, "top": true}, ... ] } ],
    "fastest": "4 мин", "slowest": "12 мин",
    "site": "ofc.generalovs.crazedns.ru"
  }
"""
import io
import os

BG = (16, 20, 28)
PANEL = (24, 32, 44)
PANEL2 = (31, 40, 54)
LINE = (44, 55, 72)
TXT = (232, 237, 245)
DIM = (139, 152, 173)
ACCENT = (79, 156, 249)
GOLD = (232, 179, 42)
SILVER = (196, 204, 216)
BRONZE = (205, 128, 72)
OK = (127, 212, 135)
BAD = (255, 157, 157)

_FONT_DIRS = [
    '/usr/share/fonts/truetype/dejavu',
    '/usr/share/fonts/dejavu',
    '/usr/share/fonts/TTF',
    '/Library/Fonts',
]


def _font(name, size):
    from PIL import ImageFont
    for d in _FONT_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def _rgb(hexcolor, default=(200, 200, 200)):
    s = str(hexcolor or '').lstrip('#')
    if len(s) == 3:
        s = ''.join(c * 2 for c in s)
    if len(s) != 6:
        return default
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return default


def _mix(c1, c2, k):
    """смешать два цвета: k=0 -> c1, k=1 -> c2"""
    return tuple(int(round(c1[i] + (c2[i] - c1[i]) * k)) for i in range(3))


def _text_w(d, text, f):
    try:
        return d.textlength(text, font=f)
    except Exception:
        return d.textsize(text, font=f)[0]


def _mixed(d, x, y, parts, fonts):
    """рисует кусочки [(текст, цвет, шрифт_или_None)] в одну строку; возвращает конечный x"""
    for text, color, fi in parts:
        f = fonts[fi or 0]
        d.text((x, y), text, font=f, fill=color)
        x += _text_w(d, text, f)
    return x


def _sign(v):
    v = int(v or 0)
    return ('+' if v > 0 else '') + str(v)


def render_series_card(card):
    from PIL import Image, ImageDraw

    W = 1080
    PAD = 44
    img = Image.new('RGB', (W, 5200), BG)
    d = ImageDraw.Draw(img)

    f_title = _font('DejaVuSans-Bold.ttf', 46)
    f_meta = _font('DejaVuSans.ttf', 26)
    f_h2 = _font('DejaVuSans-Bold.ttf', 26)
    f_name = _font('DejaVuSans-Bold.ttf', 32)
    f_num = _font('DejaVuSans-Bold.ttf', 34)
    f_num_s = _font('DejaVuSans-Bold.ttf', 26)
    f_small = _font('DejaVuSans.ttf', 24)
    f_big = _font('DejaVuSans-Bold.ttf', 50)
    f_win_sub = _font('DejaVuSans-Bold.ttf', 28)
    f_place = _font('DejaVuSans-Bold.ttf', 26)

    y = 40
    # ── шапка
    x = PAD
    d.rounded_rectangle([PAD, y, PAD + 12, y + 52], radius=6, fill=ACCENT)
    x = PAD + 26
    d.text((x, y - 2), 'OFC · ИТОГИ СЕРИИ', font=f_title, fill=TXT)
    y += 62
    meta = ' · '.join([p for p in [card.get('date'), card.get('time'), card.get('dur'),
                                   'раундов: %s' % card.get('rounds') if card.get('rounds') else None] if p])
    if meta:
        d.text((PAD, y), meta, font=f_meta, fill=DIM)
        y += 44
    y += 14

    players = card.get('players') or []
    # ── победитель
    if players:
        p = players[0]
        col = _rgb(p.get('color'))
        box_h = 132
        d.rounded_rectangle([PAD, y, W - PAD, y + box_h], radius=22, fill=PANEL, outline=LINE, width=2)
        cx, cy = PAD + 24, y + (box_h - 76) // 2
        d.ellipse([cx, cy, cx + 76, cy + 76], fill=_mix(PANEL, col, 0.85))
        d.text((cx + 38, cy + 34), '1', font=f_place, fill=(16, 20, 28), anchor='mm')
        tx = cx + 76 + 24
        d.text((tx, y + 20), 'ПОБЕДИТЕЛЬ', font=f_h2, fill=DIM)
        d.text((tx, y + 48), str(p.get('name') or ''), font=f_big, fill=col)
        name_w = _text_w(d, str(p.get('name') or ''), f_big)
        _mixed(d, tx + name_w + 18, y + 62, [
            (_sign(p.get('total')), OK if (p.get('total') or 0) > 0 else (BAD if (p.get('total') or 0) < 0 else TXT), 0),
            ('   лучших раундов: %s' % p.get('wins', 0), DIM, 2),
        ], [f_num, f_num, f_win_sub])
        y += box_h + 26

    # ── строки игроков с барами
    if players:
        d.text((PAD, y), 'ИТОГ', font=f_h2, fill=DIM)
        y += 40
        max_abs = max([abs(int(p.get('total') or 0)) for p in players] + [1])
        for p in players:
            col = _rgb(p.get('color'))
            place = int(p.get('place') or 0)
            medal = {1: GOLD, 2: SILVER, 3: BRONZE}.get(place)
            # место
            if medal:
                d.ellipse([PAD, y + 4, PAD + 42, y + 46], fill=medal)
                d.text((PAD + 21, y + 25), str(place), font=f_place, fill=(16, 20, 28), anchor='mm')
            else:
                d.ellipse([PAD, y + 4, PAD + 42, y + 46], fill=(40, 50, 66))
                d.text((PAD + 21, y + 25), str(place), font=f_place, fill=DIM, anchor='mm')
            # имя
            nm = str(p.get('short') or p.get('name') or '')
            d.text((PAD + 60, y + 2), nm, font=f_name, fill=col)
            # очки справа
            tot = int(p.get('total') or 0)
            sign = _sign(tot)
            sign_w = _text_w(d, sign, f_num)
            d.text((W - PAD - sign_w, y), sign, font=f_num, fill=OK if tot > 0 else (BAD if tot < 0 else TXT))
            # бар: двусторонняя шкала — плюсы от левого края вправо, минусы от правого края влево
            bx0 = PAD + 60
            bx1 = W - PAD - 110
            by0 = y + 44
            bw = bx1 - bx0
            d.rounded_rectangle([bx0, by0, bx1, by0 + 18], radius=9, fill=(38, 47, 62))
            frac = abs(tot) / max_abs
            fill_w = max(8, int(bw * frac))
            if tot >= 0:
                bar_col = _mix((30, 60, 40), (79, 168, 100), 0.4)
                d.rounded_rectangle([bx0, by0, bx0 + fill_w, by0 + 18], radius=9, fill=bar_col)
            else:
                bar_col = _mix((70, 35, 35), (143, 61, 61), 0.5)
                d.rounded_rectangle([bx1 - fill_w, by0, bx1, by0 + 18], radius=9, fill=bar_col)
            y += 80
        y += 6

    # ── лучший/худший раунд, темп
    lines = []
    bl = [q for q in card.get('rb') or []]
    wl = [q for q in card.get('rw') or []]
    if bl:
        lines.append(('Лучший раунд: ', bl))
    if wl:
        lines.append(('Худший раунд: ', wl))
    for title, arr in lines:
        x = PAD
        x = _mixed(d, x, y, [(title, TXT, 2)], [f_small, f_small, f_small])
        for k, q in enumerate(arr):
            part = [(' ' + q.get('short') + ' ', _rgb(q.get('color')), 2),
                    (_sign(q.get('v')), OK if (q.get('v') or 0) > 0 else (BAD if (q.get('v') or 0) < 0 else TXT), 2),
                    (' ·' if k < len(arr) - 1 else '', DIM, 2)]
            wpart = sum(_text_w(d, t, f_small) for t, _, _ in part)
            if x + wpart > W - PAD and x > PAD:
                y += 32
                x = PAD + 14
            x = _mixed(d, x, y, part, [f_small, f_small, f_small])
        y += 36
    if card.get('fastest'):
        x = _mixed(d, PAD, y, [('Темп: быстрый раунд ', DIM, 2), (str(card.get('fastest')), TXT, 2),
                               (', долгий ', DIM, 2), (str(card.get('slowest')), TXT, 2)], [f_small] * 3)
        y += 38

    # ── раунды
    lst = card.get('list') or []
    if lst:
        y += 10
        d.text((PAD, y), 'РАУНДЫ', font=f_h2, fill=DIM)
        y += 40
        for i, r in enumerate(lst):
            if y > 3700:
                d.text((PAD, y), '… ещё %d' % (len(lst) - i), font=f_small, fill=DIM)
                y += 34
                break
            d.rounded_rectangle([PAD, y, W - PAD, y + 62], radius=14, fill=PANEL if i % 2 == 0 else PANEL2)
            d.text((PAD + 18, y + 17), '%d.' % (r.get('n') or i + 1), font=f_num_s, fill=TXT)
            d.text((PAD + 62, y + 20), '%s · %s' % (r.get('t') or '', r.get('dur') or ''), font=f_small, fill=DIM)
            scores = r.get('scores') or []
            ncol = max(1, len(scores))
            col_x0 = PAD + 250
            col_w = (W - PAD - 16 - col_x0) / ncol
            fn = _font('DejaVuSans-Bold.ttf', 24 if ncol <= 4 else (20 if ncol <= 6 else 17))
            fv = _font('DejaVuSans-Bold.ttf', 28 if ncol <= 4 else (23 if ncol <= 6 else 19))
            for ci, s in enumerate(scores):
                col = _rgb(s.get('color'))
                x0 = int(col_x0 + ci * col_w)
                if s.get('top'):
                    d.ellipse([x0, y + 14, x0 + 14, y + 28], fill=GOLD)
                txt = str(s.get('short') or '')
                d.text((x0 + 20, y + 10), txt, font=fn, fill=col)
                v = int(s.get('v') or 0)
                vs = _sign(v)
                d.text((x0 + 20, y + 34), vs, font=fv, fill=OK if v > 0 else (BAD if v < 0 else TXT))
            y += 78

    # ── подвал
    y += 8
    d.line([PAD, y, W - PAD, y], fill=LINE, width=2)
    y += 18
    d.text((PAD, y), (card.get('site') or ''), font=f_small, fill=DIM)
    stamp = 'OFC'
    d.text((W - PAD - _text_w(d, stamp, f_small), y), stamp, font=f_small, fill=DIM)
    y += 46

    img = img.crop((0, 0, W, min(y, 5200)))
    buf = io.BytesIO()
    img.save(buf, 'PNG', optimize=True)
    return buf.getvalue()
