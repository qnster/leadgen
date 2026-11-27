"""Одноразовый вход в Telegram для отправки сообщений с вашего аккаунта.

1. Получите api_id и api_hash на https://my.telegram.org → API development tools.
2. Впишите их в .env: TG_API_ID=..., TG_API_HASH=...
3. Запустите:  .\\.venv\\Scripts\\python.exe scripts\\telegram_login.py
   Введите номер телефона и код из Telegram. Сессия сохранится в data/telegram.session.

Файл data/telegram.session даёт полный доступ к аккаунту — не отправляйте его никому и не коммитьте.
Лучше завести отдельный рабочий аккаунт (номер) под продажи, а не личный.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telethon.sessions import StringSession  # noqa: E402
from telethon.sync import TelegramClient  # noqa: E402

from app.config import settings  # noqa: E402
from app.messenger import SESSION_FILE  # noqa: E402

if not settings.tg_api_id or not settings.tg_api_hash:
    sys.exit("Сначала впишите TG_API_ID и TG_API_HASH в .env (их выдаёт my.telegram.org).")

with TelegramClient(StringSession(), settings.tg_api_id, settings.tg_api_hash) as client:
    me = client.get_me()
    SESSION_FILE.write_text(client.session.save())
    print(f"Готово: вошли как {me.first_name} (@{me.username}). Сессия сохранена в {SESSION_FILE}")
    print("Для хостинга (Render): скопируйте строку ниже в переменную TG_SESSION. Это ключ к аккаунту — никому не показывайте.")
    print(client.session.save())
