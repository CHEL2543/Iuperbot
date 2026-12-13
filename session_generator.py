import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession


async def main():
    print("Генератор Telegram-сессии Iuperbot")
    print("Данные вводятся только на твоём устройстве. Никому не отправляй полученную строку.\n")
    api_id = int(input("TELEGRAM_API_ID: ").strip())
    api_hash = input("TELEGRAM_API_HASH: ").strip()
    phone = input("Номер телефона с кодом страны: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            await client.send_code_request(phone)
            code = input("Код из Telegram: ").strip()
            try:
                await client.sign_in(phone=phone, code=code)
            except Exception as exc:
                if "SESSION_PASSWORD_NEEDED" in str(exc):
                    password = input("Пароль двухэтапной проверки Telegram: ")
                    await client.sign_in(password=password)
                else:
                    raise
        print("\nСЕССИЯ ГОТОВА. Сохрани её в защищённую переменную Render TELEGRAM_SESSIONS.")
        print("Не публикуй её и не отправляй в переписку.\n")
        print(client.session.save())
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
