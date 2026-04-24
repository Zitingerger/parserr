# RZD monitor: Москва → Санкт-Петербург

Проверяет раз в минуту билеты РЖД Москва → Санкт-Петербург на 30.04.2026 и 01.05.2026.
Фильтр: отправление с 30.04.2026 18:40, прибытие 01.05.2026 до 12:00.
По умолчанию уведомляет только о спальных типах вагонов: плацкарт, купе, СВ, люкс и т.п.

## Установка

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## Telegram

Скрипт обращается к РЖД напрямую, а Telegram может отправлять через отдельный proxy:

```powershell
$env:TG_BOT_TOKEN="токен_бота"
$env:TG_CHAT_ID="твой_chat_id"
$env:TG_PROXY="socks5h://127.0.0.1:10808"
python rzd_monitor.py
```

Если Telegram не настроен, будет локальный звуковой сигнал и вывод в консоль.

## Запуск

```bash
python rzd_monitor.py
```

## Настройки в `rzd_monitor.py`

- `ARRIVAL_BEFORE = datetime(2026, 5, 1, 12, 0)` — до какого времени считать прибытие утром.
- `SLEEP_ONLY=1` — отсекает сидячие вагоны.
- `CHECK_INTERVAL_SECONDS=60` — интервал проверки.


## Если появляется SSLError / UNEXPECTED_EOF_WHILE_READING

В версии v2 скрипт:
- не использует системные proxy для запросов к РЖД (`session.trust_env = False`);
- сначала пробует `http://pass.rzd.ru/...`, затем HTTPS-адреса;
- Telegram-прокси по-прежнему применяется только к запросу в Telegram.

Если всё равно падает на SSL, можно временно запустить так:

```powershell
$env:RZD_VERIFY_SSL="0"
python rzd_monitor.py
```

Но обычно достаточно v2 без этой переменной.
