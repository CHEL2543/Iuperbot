import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict

from telethon import TelegramClient, events
from telethon.sessions import StringSession

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("iuperbot")

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
sessions_data = json.loads(os.environ["TELEGRAM_SESSIONS"])
if isinstance(sessions_data, list):
    sessions = {f"account_{i + 1}": value for i, value in enumerate(sessions_data)}
elif isinstance(sessions_data, dict):
    sessions = sessions_data
else:
    raise ValueError("TELEGRAM_SESSIONS must be a JSON object or array")
sessions = {str(name): str(value) for name, value in sessions.items() if value}
if not sessions:
    raise ValueError("No Telegram sessions found in TELEGRAM_SESSIONS")

active_timers = defaultdict(set)
clients = []


def parse_duration(value):
    value = value.strip().lower()
    if re.fullmatch(r"\d+\s+\d+", value):
        minutes, seconds = map(int, value.split())
        total = minutes * 60 + seconds
    else:
        match = re.fullmatch(r"(\d+)\s*(s|sec|с|сек|m|min|м|мин|h|ч|d|д)", value)
        if not match:
            return None
        amount, unit = int(match.group(1)), match.group(2)
        multiplier = 1 if unit in {"s", "sec", "с", "сек"} else 60 if unit in {"m", "min", "м", "мин"} else 3600 if unit in {"h", "ч"} else 86400
        total = amount * multiplier
    return total if 1 <= total <= 30 * 86400 else None


def pretty_duration(seconds):
    parts = []
    for unit, label in ((86400, "д"), (3600, "ч"), (60, "м"), (1, "с")):
        amount, seconds = divmod(seconds, unit)
        if amount:
            parts.append(f"{amount}{label}")
    return " ".join(parts)


async def timer_job(client, chat_id, body, delay, key, command_event):
    try:
        await asyncio.sleep(delay)
        await client.send_message(chat_id, body)
        try:
            await command_event.edit("✅ Сообщение отправлено.")
        except Exception:
            pass
    except asyncio.CancelledError:
        try:
            await command_event.edit("🛑 Таймер отменён.")
        except Exception:
            pass
        raise
    except Exception:
        log.exception("Timer failed")
        try:
            await command_event.edit("❌ Не удалось отправить сообщение. Проверь логи.")
        except Exception:
            pass
    finally:
        active_timers[key].discard(asyncio.current_task())


def install_handlers(client, account_name):
    @client.on(events.NewMessage(outgoing=True))
    async def command_handler(event):
        text = (event.raw_text or "").strip()
        if not text.startswith("."):
            return
        command, _, rest = text.partition(" ")
        command = command.lower()

        if command in {".help", ".хелп"}:
            await event.edit(
                "🤖 Iuperbot — команды\n\n"
                ".help — помощь\n"
                ".ping — проверка связи\n"
                ".id — ID чата и отправителя\n"
                ".accounts — подключённые аккаунты\n"
                ".taimer 30s текст — отправить через 30 секунд\n"
                ".taimer 5m текст — отправить через 5 минут\n"
                ".taimer 5 10 текст — через 5 минут 10 секунд\n"
                ".stoptaimer — отменить таймеры в этом чате\n\n"
                "Таймер: от 1 секунды до 30 дней."
            )
        elif command == ".ping":
            await event.edit(f"🏓 Pong! Аккаунт: {account_name}")
        elif command == ".id":
            sender = await event.get_sender()
            chat = await event.get_chat()
            await event.edit(
                f"🆔 ID\nЧат: {event.chat_id}\n"
                f"Отправитель: {getattr(sender, 'id', 'не определён')}\n"
                f"Тип чата: {type(chat).__name__}"
            )
        elif command == ".accounts":
            names = ", ".join(sessions.keys())
            await event.edit(f"👤 Подключённые аккаунты ({len(sessions)}): {names}")
        elif command in {".stoptaimer", ".stoptimer"}:
            key = (id(client), event.chat_id)
            tasks = list(active_timers[key])
            for task in tasks:
                task.cancel()
            await event.edit(f"🛑 Отменяю таймеры в этом чате: {len(tasks)}.")
        elif command == ".taimer":
            pattern = r"^(\d+\s+\d+|\d+\s*(?:s|sec|с|сек|m|min|м|мин|h|ч|d|д))\s+([\s\S]+)$"
            match = re.match(pattern, rest, re.I)
            delay, body = None, None
            if match:
                delay = parse_duration(match.group(1))
                body = match.group(2).strip()
            else:
                duration_match = re.match(r"^(\d+\s+\d+|\d+\s*(?:s|sec|с|сек|m|min|м|мин|h|ч|d|д))\s*$", rest, re.I)
                if duration_match:
                    delay = parse_duration(duration_match.group(1))
                    replied = await event.get_reply_message()
                    if replied:
                        body = replied.raw_text or ""
            if not delay or not body:
                await event.edit(
                    "⚠️ Формат: .taimer 30s текст, .taimer 5m текст или .taimer 5 10 текст.\n"
                    "Также можно ответить на сообщение командой .taimer 30s."
                )
                return
            key = (id(client), event.chat_id)
            await event.edit(f"⏳ Таймер установлен на {pretty_duration(delay)}.")
            task = asyncio.create_task(timer_job(client, event.chat_id, body, delay, key, event))
            active_timers[key].add(task)


async def run_account(name, session_string):
    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    install_handlers(client, name)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError(f"Session for account '{name}' is not authorized. Generate a fresh session locally.")
    me = await client.get_me()
    log.info("Connected %s (@%s, id=%s)", name, me.username, me.id)
    clients.append(client)
    await client.run_until_disconnected()


async def main():
    log.info("Starting Iuperbot with %d account(s)", len(sessions))
    results = await asyncio.gather(
        *(run_account(name, session) for name, session in sessions.items()),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, Exception):
            log.error("Account stopped: %r", result)
    for client in clients:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Stopped")
