# OFC Scoreboard — счёт серии для китайского покера

Веб-приложение (PWA) для планшета или телефона: ведёт серию раздач **китайского покера** (OFC —
Open-Face Chinese Poker, «Ананас» / Pineapple OFC) на 2–8 игроков. Считает очки по линиям
(верх 3 / середина 5 / низ 5), роялти, фолы (нарушение «низ ≥ середина ≥ верх»), фэнтезиленд,
ведёт счёт серии и статистику игроков.

Расклады можно ввести **вручную** или **распознать по фото стола**: снимок уходит на небольшой
сервер, тот читает карты облачными vision-моделями и возвращает расклады в таблицу.

![Окно распознавания: ступень эскалации, модель и прогресс-бар](docs/recognition.png)

## Как работает распознавание

```
планшет/телефон (PWA)  ──JPEG──►  recognizer/server.py  ──chat/completions──►  RouterAI (vision-LLM)
        index.html                  127.0.0.1:8101                                  Claude / Gemini
```

- При съёмке делается серия из 3 кадров (пауза 200 мс), лучший по резкости и пересвету уходит
  как основное фото, второй — заранее на `/api/recognize/alt` (читается, только если понадобится).
- **Лестница моделей** (останавливается на первой чистой попытке):

  | ступень | что делает | модель | ~время | ~цена |
  |---|---|---|---|---|
  | 1 | всё фото целиком, линии 3/5/5 | Gemini Flash latest | 4–8 с | ~0.2 ₽ |
  | 2 | второй кадр серии (иначе повтор) | Gemini Flash latest | 4–8 с | ~0.2 ₽ |
  | 3 | другая модель, другое семейство | Claude Haiku 5.5 | 2–8 с | ~0.04 ₽ |
  | 4 | bbox раскладов + кроп на каждого | Gemini 3.1 Pro | 20–30 с | ~1 ₽ |
  | 5 | то же по второму кадру | Gemini 3.1 Pro | 20–30 с | ~1 ₽ |

  Следующая ступень включается, только если в раскладе нашёлся дубль карты (одна колода — 52 карты),
  не все 13 карт или нераспознанная карта. Поэтому обычное чтение не платит за надёжность.
- **Проверка мастей** после успешного чтения: второе чтение всего фото (Gemini 3.1 Flash Lite) и
  сверка с первым чтением; при расхождении решает цвет пикселей карты, при неоднозначности —
  точечный переспрос по одной карте.
- Ход распознавания видно в окне: полоса с процентом, текущий шаг с именем модели и список всех
  ожидаемых шагов; подробности — вкладка «Программа».

![Вкладка «Программа»: описание распознавания](docs/program.png)

## Установка

### 1. Распознаватель (Python 3.10+)

```bash
git clone https://github.com/gp131313/ofc-scoreboard.git
cd ofc-scoreboard
pip install -r requirements.txt
```

Нужен ключ [RouterAI](https://routerai.ru) (OpenAI-совместимый шлюз к vision-LLM; оплачиваются
только запросы, цены — копейки за фото). Ключ задаётся переменной окружения или файлом:

```bash
export ROUTERAI_API_KEY=...
# или: положить строку HERMES_CUSTOM_ROUTERAI_API_KEY=... в файл OFC_ENV_FILE (по умолчанию ~/.hermes/.env)
```

Запуск (слушает только localhost, наружу отдаёт nginx):

```bash
python3 recognizer/server.py 8101
```

Состояние серии, устройства и ПИН-код ведущего хранятся в каталоге `OFC_STATE_DIR`
(по умолчанию `~/.hermes/state`). Первичная настройка:

```bash
python3 recognizer/server.py pin 1313          # ПИН ведущего (4–12 цифр)
python3 recognizer/server.py invite --player 0 # одноразовая ссылка-приглашение на устройство
python3 recognizer/server.py devices           # список устройств
```

### 2. Клиент (PWA)

Файлы `index.html`, `sw.js`, `manifest.webmanifest`, `icons/` — статичные. Отдайте каталог любой
HTTPS-точкой (nginx), а запросы `/api/` проксируйте на распознаватель:

```nginx
location /api/ { proxy_pass http://127.0.0.1:8101; }
```

Откройте адрес на планшете — вкладка «Подключить» покажет QR-ссылку, новое устройство входит
только по приглашению ведущего (кнопка «Пригласить»).

### Без распознавателя

Приложение полностью работает и **без сервера**: расклады вводятся вручную кнопкой
«или ввести карты вручную» — распознавание по фото тогда просто не используется.

## Проверки

```bash
python3 tests/test_escalation.py    # лестница эскалации, второй кадр, HTTP-API (на моках, без сети)
python3 tests/test_deal_edit.py     # правка раздачи и подсчёт
python3 tests/test_server_fixes.py  # серверные исправления
node tests/core_regress.js          # регресс ядра подсчёта (JS)
```

## Ограничения

- Точность зависит от фото: ровный свет, карты не веером, все 13 карт видны. Снимки «боком»
  (поворот 90°/270°) модели не читают — снимайте как обычно, учёт EXIF-поворотов есть.
- Распознавание платное (RouterAI) и требует интернета; ручной ввод бесплатен и офлайновый.
- ПИН-код, приглашения и роли — «домашние», не рассчитаны на публичный многопользовательский сервис.
- Названия моделей и их цены — по состоянию на каталог RouterAI; при смене моделей поправьте
  константы `MODEL`, `MODEL_ALT`, `MODEL_PRO` в `recognizer/server.py`.

## Поддержать

Если проект пригодился — можно кинуть на кофе:

- **Dogecoin**: `D7z9UaBsmcV7EqJo5Y5fdLG9xUNw47dNgr`

Реквизиты и другие варианты — в [DONATE.md](DONATE.md).

## Лицензия

MIT — см. [LICENSE](LICENSE).

## English

OFC Scoreboard is a PWA scoreboard for Open-Face Chinese Poker (2–8 players): manual card entry or
photo recognition of the table. A small Python server (`recognizer/server.py`) sends the photo to
vision LLMs through RouterAI and returns the hands; a 5-step escalation ladder (second frame of the
burst → another model family → per-player crops on a pro model) runs only when a duplicate or an
incomplete hand is found. The app works fully offline with manual entry — the recognizer is optional.

Install: `pip install -r requirements.txt`, set `ROUTERAI_API_KEY`, run `python3 recognizer/server.py 8101`,
serve the static files over HTTPS with `/api/` proxied to the recognizer. Node.js tests in `tests/` run
without network. MIT license. Donations: Dogecoin `D7z9UaBsmcV7EqJo5Y5fdLG9xUNw47dNgr`.
