"""Уведомления менеджеру о горячих лидах: ответ на письмо, ответ в мессенджере, просмотр аудита,
клик по ссылке на запись. Скорость реакции решает: ответ в первый час конвертируется в разы лучше.

Канал 1 — Telegram-бот (бесплатно): TG_NOTIFY_BOT_TOKEN в .env, chat id подхватывается кнопкой
в «Настройках» после того, как вы написали боту /start.
Канал 2 — если бота нет, но подключён рабочий Telegram-аккаунт, пишем в его «Избранное».
"""
import asyncio
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import KV, Event
from .utils import utcnow

CHAT_KEY = "notify_chat_id"


def chat_id(db: Session) -> str | None:
    if settings.tg_notify_chat_id:
        return settings.tg_notify_chat_id
    row = db.get(KV, CHAT_KEY)
    return str(row.value) if row and row.value else None


def bot_ready(db: Session) -> bool:
    return bool(settings.tg_notify_bot_token and chat_id(db))


def discover_chat(db: Session) -> str | None:
    """Находит chat id по последнему сообщению боту (нужно один раз написать ему /start)."""
    if not settings.tg_notify_bot_token:
        return None
    r = httpx.get(f"https://api.telegram.org/bot{settings.tg_notify_bot_token}/getUpdates", timeout=20)
    r.raise_for_status()
    chats = [u.get("message", {}).get("chat", {}).get("id") for u in r.json().get("result", [])]
    chats = [c for c in chats if c]
    if not chats:
        return None
    value = str(chats[-1])
    row = db.get(KV, CHAT_KEY)
    if row is None:
        db.add(KV(key=CHAT_KEY, value=value))
    else:
        row.value = value
    db.commit()
    return value


def _send_bot(db: Session, text: str) -> bool:
    cid = chat_id(db)
    if not (settings.tg_notify_bot_token and cid):
        return False
    r = httpx.post(f"https://api.telegram.org/bot{settings.tg_notify_bot_token}/sendMessage", timeout=20,
                   json={"chat_id": cid, "text": text[:4000], "disable_web_page_preview": True})
    return r.status_code == 200


async def _send_saved(text: str) -> None:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    from .messenger import _session_string
    client = TelegramClient(StringSession(_session_string()), settings.tg_api_id, settings.tg_api_hash)
    async with client:
        await client.send_message("me", text[:4000], link_preview=False)


def send(db: Session, text: str) -> str:
    """Отправляет уведомление и возвращает канал: bot / saved / none."""
    try:
        if _send_bot(db, text):
            return "bot"
    except Exception:
        pass
    try:
        from .messenger import telegram_ready
        if telegram_ready():
            asyncio.run(_send_saved(text))
            return "saved"
    except Exception:
        pass
    return "none"


def lead_alert(db: Session, company, kind: str, text: str, cooldown_hours: int = 12) -> bool:
    """Одно уведомление на лид и тип события за cooldown_hours, чтобы не спамить."""
    tag = f"notified:{kind}"[:40]
    since = utcnow() - timedelta(hours=cooldown_hours)
    if company is not None and db.scalar(select(Event.id).where(Event.company_id == company.id, Event.kind == tag,
                                                                 Event.created_at >= since)):
        return False
    link = f"{settings.public_base_url}/leads/{company.id}" if company is not None else settings.public_base_url
    channel = send(db, f"{text}\n{link}")
    db.add(Event(company_id=company.id if company is not None else None, kind=tag, meta={"channel": channel}))
    db.commit()
    return channel != "none"
