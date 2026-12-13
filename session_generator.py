import asyncio
import getpass
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
SESSION_DIR = None


def save_env_value(key, value):
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    prefix = key + "="
    for index, line in enumerate(lines):
        if line.strip().startswith(prefix):
            lines[index] = prefix + value
            break
    else:
        lines.append(prefix + value)
    ENV_PATH.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    os.environ[key] = value


def require_local_value(key, prompt, secret=False):
    value = os.getenv(key, "").strip()
    if not value:
        value = (getpass.getpass(prompt) if secret else input(prompt)).strip()
        if not value:
            raise ValueError(f"{key} cannot be empty.")
        save_env_value(key, value)
    return value


async def main():
    load_dotenv(ENV_PATH)
    if not os.getenv("MANAGER_BOT_USERNAME", "").strip():
        save_env_value("MANAGER_BOT_USERNAME", "UzerBotIlushi_bot")
    api_id = int(require_local_value("TELEGRAM_API_ID", "Telegram API ID: "))
    api_hash = require_local_value("TELEGRAM_API_HASH", "Telegram API Hash (hidden input): ", secret=True)

    session_dir = Path(os.getenv("SESSION_DIR", str(BASE_DIR / "sessions")))
    if not session_dir.is_absolute():
        session_dir = BASE_DIR / session_dir
    session_dir.mkdir(parents=True, exist_ok=True)
    name = input("Имя аккаунта для списка (например main или second) [main]: ").strip() or "main"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
        raise ValueError("Имя должно содержать только латинские буквы, цифры, _ или - (до 32 символов).")
    if not os.getenv("MANAGER_ACCOUNT", "").strip():
        save_env_value("MANAGER_ACCOUNT", name)

    session_path = session_dir / f"{name}.session"
    if session_path.exists():
        answer = input(f"Сессия {name} уже существует. Пересоздать её? (y/N): ").strip().lower()
        if answer not in {"y", "yes", "д", "да"}:
            print("Отменено. Существующая сессия не изменена.")
            return

    temporary_path = session_dir / f"{name}.pending.session"
    if temporary_path.exists():
        temporary_path.unlink()

    client = TelegramClient(str(temporary_path), api_id, api_hash, flood_sleep_threshold=60)
    success = False
    try:
        await client.connect()
        if not await client.is_user_authorized():
            phone = input("Номер телефона с кодом страны: ").strip()
            await client.send_code_request(phone)
            code = input("Код входа из Telegram: ").strip()
            try:
                await client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                password = getpass.getpass("Пароль двухэтапной проверки Telegram: ")
                await client.sign_in(password=password)

        me = await client.get_me()
        success = True
    except Exception:
        if client.is_connected():
            await client.disconnect()
        if temporary_path.exists():
            temporary_path.unlink()
        raise
    finally:
        if client.is_connected():
            await client.disconnect()

    if success:
        os.replace(temporary_path, session_path)
        try:
            os.chmod(session_path, 0o600)
        except OSError:
            pass
        print("\n✅ Сессия создана.")
        print(f"Аккаунт: {me.first_name or ''} (@{me.username or 'без username'})")
        print(f"ID: {me.id}")
        print(f"Файл: {session_path.relative_to(BASE_DIR) if session_path.is_relative_to(BASE_DIR) else session_path}")
        print("Файл сессии даёт полный доступ к аккаунту. Не отправляй его никому и не загружай в GitHub.")
    else:
        if temporary_path.exists():
            temporary_path.unlink()


if __name__ == "__main__":
    asyncio.run(main())
