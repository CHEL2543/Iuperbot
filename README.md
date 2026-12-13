# Iuperbot

Telegram userbot на Telethon. Работает как постоянный фоновый процесс.

## Возможности

- Несколько Telegram-аккаунтов в одном процессе.
- .help, .ping, .id, .accounts.
- Отложенная отправка в текущий чат: .taimer 30s текст или .taimer 5m текст.
- Формат .taimer 5 10 текст означает 5 минут 10 секунд.
- Можно ответить на сообщение командой .taimer 30s.
- .stoptaimer отменяет активные таймеры в текущем чате.

## Переменные окружения

- TELEGRAM_API_ID — API ID из my.telegram.org.
- TELEGRAM_API_HASH — API Hash из my.telegram.org.
- TELEGRAM_SESSIONS — JSON-объект вида {"main":"SESSION_STRING","second":"SESSION_STRING_2"}.

Сессия Telegram даёт доступ к аккаунту. Храни её только в секретных переменных хостинга. Не публикуй её в GitHub и не отправляй в чаты.

## Получение сессии

Запусти локально python session_generator.py, введи данные Telegram и подтверди вход. Скрипт напечатает StringSession. Вводи её только в защищённые переменные Render. Для второго аккаунта запусти скрипт ещё раз.

## Локальный запуск

pip install -r requirements.txt
python main.py

## Render

Проект содержит render.yaml для Background Worker. В Blueprint указан план Starter, который может быть платным. Не создавай и не запускай сервис, пока не проверишь стоимость и не подтвердил её.
