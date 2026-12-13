import asyncio
import logging
import os
import re
import time
from pathlib import Path
from collections import defaultdict

from dotenv import load_dotenv
from telethon import TelegramClient, events, errors

from scheduler import JobStore, format_duration, parse_duration

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("iuperbot")

api_id_value = os.getenv("TELEGRAM_API_ID", "").strip()
api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
if not api_id_value or not api_hash:
    raise RuntimeError("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in the local .env file.")
API_ID = int(api_id_value)

session_dir = Path(os.getenv("SESSION_DIR", str(BASE_DIR / "sessions")))
if not session_dir.is_absolute():
    session_dir = BASE_DIR / session_dir
session_files = sorted(
    path for path in session_dir.glob("*.session")
    if not path.name.endswith(".pending.session")
)
if not session_files:
    raise RuntimeError("No .session files found. Run: python session_generator.py")

sessions = {path.stem: path for path in session_files}
MANAGER_BOT_USERNAME = (os.getenv("MANAGER_BOT_USERNAME", "").strip() or "UzerBotIlushi_bot").lstrip("@")
MANAGER_ACCOUNT = os.getenv("MANAGER_ACCOUNT", next(iter(sessions)))
if MANAGER_ACCOUNT not in sessions:
    raise RuntimeError(f"MANAGER_ACCOUNT '{MANAGER_ACCOUNT}' has no matching session file.")

database_path = Path(os.getenv("DATABASE_PATH", str(BASE_DIR / "data" / "iuperbot.sqlite3")))
if not database_path.is_absolute():
    database_path = BASE_DIR / database_path
store = JobStore(database_path)


def acquire_instance_lock():
    lock_path = database_path.parent / "iuperbot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(" ")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        handle.close()
        raise RuntimeError("Iuperbot is already running with this database. Stop the other process first.")
    return handle


instance_lock_handle = acquire_instance_lock()
recovered = store.recover_interrupted_jobs()
if recovered:
    log.warning("%d interrupted timer(s) marked uncertain to prevent duplicate sends", recovered)

clients = {}
account_states = {name: "starting" for name in sessions}
manager_bot_id = None
manager_bot_entity = None
send_locks = defaultdict(asyncio.Lock)
last_send_at = defaultdict(float)
MIN_SEND_GAP = 1.2


def split_timer_and_body(rest):
    rest = (rest or "").strip()
    if parse_duration(rest) is not None:
        return rest, None
    legacy = re.match(r"^(\d+\s+\d+)\s+([\s\S]+)$", rest)
    if legacy:
        return legacy.group(1), legacy.group(2).strip()

    units = re.match(
        r"^((?:\d+\s*(?:sec|s|сек|с|min|m|мин|м|hr|h|ч|d|д)\s*)+)\s+([\s\S]+)$",
        rest,
        re.IGNORECASE,
    )
    if units:
        return units.group(1).strip(), units.group(2).strip()

    bare_seconds = re.match(r"^(\d+)\s+([\s\S]+)$", rest)
    if bare_seconds:
        return bare_seconds.group(1), bare_seconds.group(2).strip()
    return None, None


def job_line(job, now=None):
    now = time.time() if now is None else now
    status_labels = {
        "pending": "ожидает",
        "paused": "на паузе",
        "sending": "отправляется",
        "uncertain": "неизвестно, проверь отправку",
        "failed": "ошибка",
    }
    remaining = max(0, int(job["due_at"] - now))
    body = job["body"].replace("\n", " ")[:70]
    return (
        f"#{job['id']} · {status_labels.get(job['status'], job['status'])} · "
        f"{format_duration(remaining)} · {body}"
    )


async def safe_send(client, account_name, chat_id, body):
    lock = send_locks[account_name]
    async with lock:
        wait = MIN_SEND_GAP - (time.monotonic() - last_send_at[account_name])
        if wait > 0:
            await asyncio.sleep(wait)
        result = await client.send_message(int(chat_id), body)
        last_send_at[account_name] = time.monotonic()
        return result


async def scheduler_loop(account_name, client):
    while True:
        if not client.is_connected():
            await asyncio.sleep(2)
            continue

        jobs = store.claim_due_jobs(account_name, time.time(), limit=1)
        if not jobs:
            await asyncio.sleep(1)
            continue

        for job in jobs:
            try:
                await safe_send(client, account_name, job["chat_id"], job["body"])
            except errors.FloodWaitError as exc:
                delay = max(1, int(getattr(exc, "seconds", 1)))
                store.retry_job(job["id"], time.time() + delay, f"FloodWait: {delay}s")
                log.warning("Timer #%s delayed by FloodWait for %ss", job["id"], delay)
            except errors.SlowModeWaitError as exc:
                delay = max(1, int(getattr(exc, "seconds", 1)))
                store.retry_job(job["id"], time.time() + delay, f"Slow mode: {delay}s")
                log.warning("Timer #%s delayed by chat slow mode for %ss", job["id"], delay)
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                store.mark_uncertain(job["id"], f"Network result uncertain: {exc}")
                log.exception("Timer #%s has an uncertain send result", job["id"])
            except Exception as exc:
                store.mark_failed(job["id"], f"{type(exc).__name__}: {exc}")
                log.exception("Timer #%s failed", job["id"])
            else:
                store.mark_sent(job["id"])
                source_message_id = job.get("source_message_id")
                if source_message_id:
                    try:
                        await client.edit_message(
                            job["chat_id"],
                            source_message_id,
                            f"✅ Таймер #{job['id']}: сообщение отправлено.",
                        )
                    except Exception:
                        log.debug("Could not update timer command message #%s", job["id"])
            await asyncio.sleep(0.2)


async def handle_timer(event, account_name, rest):
    lowered = rest.strip().lower()

    if lowered in {"list", "список"}:
        jobs = store.list_jobs(account_name, event.chat_id)
        if not jobs:
            await event.edit("📭 В этом чате нет активных таймеров.")
        else:
            await event.edit("⏱ Таймеры:\n" + "\n".join(job_line(job) for job in jobs))
        return

    if lowered in {"cancel all", "отменить все", "stop"}:
        count = store.cancel_all(account_name, event.chat_id)
        await event.edit(f"🛑 Отменено таймеров: {count}.")
        return

    action_match = re.match(r"^(cancel|pause|resume|retry|отмена|пауза|продолжить)\s+(\d+)$", lowered)
    if action_match:
        action, job_id = action_match.group(1), int(action_match.group(2))
        if action in {"cancel", "отмена"}:
            ok = store.cancel_job(job_id, account_name, event.chat_id)
            message = "отменён" if ok else "не найден, уже выполняется или уже завершён"
        elif action in {"pause", "пауза"}:
            ok = store.pause_job(job_id, account_name, event.chat_id)
            message = "приостановлен" if ok else "не найден или не ожидает отправки"
        elif action in {"resume", "продолжить"}:
            ok = store.resume_job(job_id, account_name, event.chat_id)
            message = "возобновлён" if ok else "не найден или не на паузе"
        else:
            ok = store.retry_uncertain(job_id, account_name, event.chat_id)
            message = "повторная отправка поставлена в очередь" if ok else "не найден или не имеет неопределённого статуса"
        await event.edit(f"{'✅' if ok else '⚠️'} Таймер #{job_id}: {message}.")
        return

    info_match = re.match(r"^info\s+(\d+)$", lowered)
    if info_match:
        job = store.get_job(int(info_match.group(1)), account_name, event.chat_id)
        if not job:
            await event.edit("Таймер в этом чате не найден.")
        else:
            await event.edit(
                f"⏱ Таймер #{job['id']}\n"
                f"Статус: {job['status']}\n"
                f"Отправка: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(job['due_at']))}\n"
                f"Попытки: {job['attempts']}\n"
                f"Текст: {job['body'][:500]}\n"
                f"Ошибка: {job.get('last_error') or 'нет'}"
            )
        return

    duration_text, body = split_timer_and_body(rest)
    delay = parse_duration(duration_text) if duration_text is not None else None
    if delay and not body:
        reply = await event.get_reply_message()
        body = (reply.raw_text or "").strip() if reply else ""

    if not delay or not body:
        await event.edit(
            "⚠️ Формат:\n"
            ".taimer 30s текст\n"
            ".taimer 5m текст\n"
            ".taimer 5 10 текст — 5 минут 10 секунд\n"
            ".taimer 1h 30m текст\n\n"
            "Можно ответить на текстовое сообщение командой .taimer 30s.\n"
            "Список: .taimer list; отмена: .taimer cancel ID."
        )
        return

    due_at = time.time() + delay
    job_id = store.add_job(
        account_name,
        event.chat_id,
        body,
        due_at,
        source_message_id=event.id,
    )
    await event.edit(
        f"⏳ Таймер #{job_id} установлен на {format_duration(delay)}.\n"
        "Список: .taimer list · Отмена: .taimer cancel " + str(job_id)
    )


def install_handlers(client, account_name):
    @client.on(events.NewMessage(outgoing=True))
    async def outgoing_commands(event):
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
                ".id — ID чата и аккаунта\n"
                ".accounts — подключённые аккаунты\n"
                ".taimer 30s текст — таймер\n"
                ".taimer 5 10 текст — 5 минут 10 секунд\n"
                ".taimer 1h 30m текст — несколько единиц времени\n"
                ".taimer list — список таймеров в чате\n"
                ".taimer cancel ID — отменить таймер\n"
                ".taimer pause ID / .taimer resume ID\n"
                ".taimer retry ID — повторить неопределённую отправку\n"
                ".stoptaimer — отменить все ожидающие таймеры в чате\n\n"
                "Таймеры хранятся в SQLite и переживают перезапуск процесса."
            )
        elif command == ".ping":
            started = time.monotonic()
            await client.get_me()
            elapsed = int((time.monotonic() - started) * 1000)
            await event.edit(f"🏓 Pong! {elapsed} мс · аккаунт {account_name}")
        elif command == ".id":
            me = await client.get_me()
            chat = await event.get_chat()
            await event.edit(
                f"🆔 ID\nЧат: {event.chat_id}\n"
                f"Аккаунт: {me.id}\n"
                f"Тип чата: {type(chat).__name__}"
            )
        elif command == ".accounts":
            lines = [
                f"• {name}: {'🟢 онлайн' if account_states.get(name) == 'online' else '⚪ ' + account_states.get(name, 'offline')}"
                for name in sessions
            ]
            await event.edit("👤 Аккаунты:\n" + "\n".join(lines))
        elif command in {".taimer", ".таймер"}:
            await handle_timer(event, account_name, rest)
        elif command in {".stoptaimer", ".stoptimer"}:
            count = store.cancel_all(account_name, event.chat_id)
            await event.edit(f"🛑 Отменено таймеров: {count}.")


async def execute_remote_action(action, account_name, chat_value, payload):
    if action == "ping":
        return "PONG"
    if action in {"status", "accounts"}:
        return "\n".join(
            f"{name}: {account_states.get(name, 'offline')}"
            for name in sessions
        )

    if account_name not in sessions:
        raise ValueError(f"Unknown account: {account_name}")

    if action == "send":
        target = clients.get(account_name)
        if not target or not target.is_connected():
            raise RuntimeError(f"Account '{account_name}' is offline.")
        if not chat_value:
            raise ValueError("chat_id is required.")
        await safe_send(target, account_name, int(chat_value), payload)
        return f"Message sent by {account_name} to chat {chat_value}."

    if action == "timer":
        if not chat_value or "\n" not in payload:
            raise ValueError("Expected chat_id and payload 'duration\\nmessage'.")
        duration_text, body = payload.split("\n", 1)
        delay = parse_duration(duration_text)
        if not delay or not body.strip():
            raise ValueError("Invalid timer duration or empty message.")
        job_id = store.add_job(
            account_name,
            int(chat_value),
            body.strip(),
            time.time() + delay,
        )
        return f"Timer #{job_id} created for {format_duration(delay)}."

    if action == "jobs":
        if not chat_value:
            raise ValueError("chat_id is required.")
        jobs = store.list_jobs(account_name, int(chat_value))
        return "\n".join(job_line(job) for job in jobs) if jobs else "No active timers."

    if action == "cancel":
        if not chat_value:
            raise ValueError("chat_id is required.")
        ok = store.cancel_job(int(payload), account_name, int(chat_value))
        return "Timer cancelled." if ok else "Timer not found or cannot be cancelled."

    if action == "stopall":
        if not chat_value:
            raise ValueError("chat_id is required.")
        count = store.cancel_all(account_name, int(chat_value))
        return f"Cancelled {count} timer(s)."

    if action in {"pause", "resume", "retry"}:
        if not chat_value:
            raise ValueError("chat_id is required.")
        job_id = int(payload)
        if action == "pause":
            ok = store.pause_job(job_id, account_name, int(chat_value))
        elif action == "resume":
            ok = store.resume_job(job_id, account_name, int(chat_value))
        else:
            ok = store.retry_uncertain(job_id, account_name, int(chat_value))
        return "Done." if ok else "Timer not found or status does not allow this action."

    raise ValueError(f"Unknown remote action: {action}")


async def remote_manager_command(event, client):
    if not event.is_private or manager_bot_id is None:
        return
    sender = await event.get_sender()
    if not sender or not getattr(sender, "bot", False) or sender.id != manager_bot_id:
        return

    raw = (event.raw_text or "").strip()
    if not raw.startswith("!IUPERBOT|"):
        return
    parts = raw.split("|", 6)
    if len(parts) != 7 or parts[1] != "1":
        return

    _, _, request_id, action, account_name, chat_value, payload = parts
    try:
        result = await execute_remote_action(
            action.strip().lower(),
            account_name.strip() or MANAGER_ACCOUNT,
            chat_value.strip(),
            payload,
        )
        status = "OK"
    except Exception as exc:
        log.exception("Remote action %s failed", action)
        result = f"{type(exc).__name__}: {exc}"
        status = "ERROR"

    response = f"!IUPERBOT_RESULT|1|{request_id}|{status}\n{str(result)[:3000]}"
    try:
        await client.send_message(sender, response, reply_to=event.id)
        try:
            await event.delete()
        except Exception:
            log.debug("Could not remove processed manager command message")
    except Exception:
        log.exception("Could not send remote command response")


async def run_account(account_name, session_path):
    global manager_bot_id, manager_bot_entity

    backoff = 5
    while True:
        client = TelegramClient(
            str(session_path),
            API_ID,
            api_hash,
            flood_sleep_threshold=60,
            connection_retries=5,
            retry_delay=2,
            auto_reconnect=True,
        )
        install_handlers(client, account_name)
        if account_name == MANAGER_ACCOUNT:
            async def manager_handler(event):
                await remote_manager_command(event, client)
            client.add_event_handler(manager_handler, events.NewMessage(incoming=True))

        scheduler_task = None
        try:
            account_states[account_name] = "connecting"
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError(
                    f"Session '{account_name}' is not authorized. Run session_generator.py again."
                )
            me = await client.get_me()
            clients[account_name] = client
            account_states[account_name] = "online"
            log.info("Connected %s (@%s, id=%s)", account_name, me.username, me.id)

            if account_name == MANAGER_ACCOUNT and MANAGER_BOT_USERNAME:
                try:
                    manager_bot_entity = await client.get_entity(MANAGER_BOT_USERNAME)
                    if not getattr(manager_bot_entity, "bot", False):
                        raise RuntimeError("MANAGER_BOT_USERNAME does not point to a Telegram bot.")
                    manager_bot_id = manager_bot_entity.id
                    log.info("Manager bridge enabled for @%s (id=%s)", MANAGER_BOT_USERNAME, manager_bot_id)
                except Exception:
                    manager_bot_id = None
                    manager_bot_entity = None
                    log.exception("Could not resolve manager bot; remote control is disabled")

            scheduler_task = asyncio.create_task(scheduler_loop(account_name, client))
            await client.catch_up()
            backoff = 5
            await client.run_until_disconnected()
            log.warning("Account %s disconnected; reconnecting", account_name)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Account %s stopped unexpectedly", account_name)
        finally:
            account_states[account_name] = "offline"
            if clients.get(account_name) is client:
                clients.pop(account_name, None)
            if account_name == MANAGER_ACCOUNT:
                manager_bot_id = None
                manager_bot_entity = None
            if scheduler_task:
                scheduler_task.cancel()
                try:
                    await scheduler_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Scheduler shutdown error for %s", account_name)
            if client.is_connected():
                await client.disconnect()

        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 300)


async def main():
    log.info("Starting Iuperbot with %d account(s)", len(sessions))
    if not MANAGER_BOT_USERNAME:
        log.info("Manager bridge disabled until MANAGER_BOT_USERNAME is configured")
    tasks = [
        asyncio.create_task(run_account(name, path), name=f"account:{name}")
        for name, path in sessions.items()
    ]
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Iuperbot stopped by operator")
