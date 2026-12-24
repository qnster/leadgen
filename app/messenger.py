"""Лидогенерация через мессенджеры.

Поток: компания с опубликованным Telegram / WhatsApp -> нейтральное приветствие (одобряет админ, можно пачкой)
-> отправка -> ответ лида -> AI разбирает боли и пишет предложение (одобряет админ) -> по кнопке AI-прототип.

Telegram: отправка и чтение ответов идут с вашего аккаунта через официальный API (Telethon), только одобренные
сообщения и не больше TG_DAILY_LIMIT в день — иначе Telegram блокирует аккаунт за спам.
WhatsApp: у WhatsApp нет разрешённого способа писать первым тем, кто не давал согласия, а неофициальные боты
приводят к бану номера. Поэтому админка готовит текст и ссылку wa.me — менеджер нажимает и отправляет сам.
Instagram / Facebook: официальные API Meta разрешают только отвечать тем, кто написал первым, а боты для
директа нарушают правила и ведут к блокировке. Поэтому так же вручную: ссылка ig.me / m.me + копирование текста.
"""
import re
import asyncio
import random
import time
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ai, compliance
from .collectors.common import is_suppressed
from .config import BASE_DIR, settings
from .models import ChatMessage, Company, Conversation, Event, Social, Suppression
from .outreach import business_hours
from .utils import utcnow

SESSION_FILE = BASE_DIR / "data" / "telegram.session"
ACTIVE = ("greeting_sent", "replied", "pitch_draft", "pitch_approved", "pitch_sent", "talking")
MESSENGER_ALLOWED = compliance.EMAIL_ALLOWED | compliance.EVIDENCE_REQUIRED


def _session_string() -> str:
    if settings.tg_session:
        return settings.tg_session.strip()
    return SESSION_FILE.read_text().strip() if SESSION_FILE.exists() else ""


def telegram_paused(db: Session) -> bool:
    last = db.scalar(select(Event).where(Event.kind == "tg_pause").order_by(Event.created_at.desc()))
    return bool(last and utcnow() - last.created_at < timedelta(hours=48))


def telegram_ready() -> bool:
    return bool(settings.tg_api_id and settings.tg_api_hash and _session_string())


CHANNEL_PRIORITY = ["telegram", "whatsapp", "instagram", "facebook"]
CHANNEL_LABELS = {"telegram": "Telegram", "whatsapp": "WhatsApp", "instagram": "Instagram", "facebook": "Facebook"}


def daily_limit(channel: str) -> int:
    return {"telegram": settings.tg_daily_limit, "whatsapp": settings.wa_daily_limit,
            "instagram": settings.ig_daily_limit, "facebook": settings.fb_daily_limit}.get(channel, 10)


def is_manual(conv: Conversation) -> bool:
    """Отправляет человек: всё, кроме Telegram с подключённым аккаунтом."""
    return not (conv.channel == "telegram" and telegram_ready())


def dm_link(conv: Conversation, text: str = "") -> str:
    h = conv.handle.lstrip("@+")
    if conv.channel == "whatsapp":
        return f"https://wa.me/{h}?text={quote(text)}"
    if conv.channel == "telegram":
        return f"https://t.me/{h}"
    if conv.channel == "instagram":
        return f"https://ig.me/m/{h}"
    if conv.channel == "facebook":
        return f"https://m.me/{h}"
    return "#"


wa_link = dm_link  # совместимость


def _tokens(s: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", s.lower()) if len(t) >= 4}


def social_matches_company(social: Social, company: Company) -> bool:
    """Отсев чужих профилей: шаблоны сайтов, регистраторы доменов, конструкторы."""
    if social.kind in ("telegram", "whatsapp"):
        return True
    handle = re.sub(r"[^a-z0-9]", "", social.handle.lower())
    base = re.sub(r"[^a-z0-9]", "", company.domain.split(".")[0].lower())
    words = _tokens(company.name or "") | _tokens(company.domain.split(".")[0])
    if len(base) >= 4 and (base in handle or handle in base):
        return True
    return any(w in handle for w in words)


def sent_today(db: Session, channel: str) -> int:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return db.scalar(select(func.count(ChatMessage.id)).join(Conversation).where(
        Conversation.channel == channel, ChatMessage.direction == "out", ChatMessage.sent_at >= start)) or 0


def _history(conv: Conversation) -> list[dict]:
    return [{"direction": m.direction, "text": m.text} for m in conv.messages
            if m.status in ("sent", "received")]


# ------------------------------------------------------------------ 1. приветствия

def messenger_allowed(company: Company) -> tuple[bool, str]:
    cc = (company.country or "").upper()
    if cc in compliance.EMAIL_BLOCKED:
        return False, f"{cc}: холодные сообщения без согласия запрещены"
    if cc not in MESSENGER_ALLOWED:
        return False, f"{cc or 'страна не определена'}: правила не заданы — ручная проверка"
    if cc in compliance.NEEDS_PRIVACY_NOTICE and not compliance.privacy_ready("messenger"):
        return False, compliance.NO_POLICY_NOTE.format(cc=cc)
    if cc == "GB":
        return True, "UK: писать только компаниям (Ltd/PLC/LLP), не ИП"
    return True, "Контакт опубликован компанией (сайт / карта) — сохранено как источник"


def create_conversations(db: Session, log=print, limit: int = 30) -> int:
    with_messenger = select(Social.company_id).where(Social.kind.in_(CHANNEL_PRIORITY))
    rows = db.scalars(
        select(Company)
        .where(Company.id.in_(with_messenger), Company.is_demo.is_(False),
               Company.brief.isnot(None), Company.tier.in_(["A", "B"]),
               Company.status.notin_(["disqualified", "unsubscribed", "archived", "ignored", "lost", "won"]))
        .order_by(Company.score.desc().nullslast()).limit(limit * 3)).all()
    created = 0
    for c in rows:
        if created >= limit:
            break
        if db.scalar(select(Conversation.id).where(Conversation.company_id == c.id)):
            continue
        ok, note = messenger_allowed(c)
        if not ok or is_suppressed(db, c.domain):
            continue
        if c.source not in ("osm", "places") and (c.brief or {}).get("size_guess") not in ("1-10", "11-50"):
            continue  # у компаний покрупнее мессенджер на сайте — это поддержка клиентов, не владелец
        socials = sorted([s for s in c.socials if s.kind in CHANNEL_PRIORITY and social_matches_company(s, c)],
                         key=lambda s: CHANNEL_PRIORITY.index(s.kind))
        s = next((s for s in socials if not is_suppressed(db, s.handle)), None)
        if not s:
            continue
        owner = (c.brief or {}).get("owner_name")
        conv = Conversation(company_id=c.id, channel=s.kind, handle=s.handle, owner_name=owner)
        conv.messages.append(ChatMessage(direction="out", kind="greeting", text=ai.write_greeting(c, owner)))
        db.add(conv)
        c.channel, c.status = "messenger", "contacted" if c.status == "contacted" else "queued"
        c.compliance_note = note
        created += 1
        db.commit()
    log(f"Мессенджеры: новых диалогов {created}")
    return created


# ------------------------------------------------------------------ 2. Telegram (официальный API)

async def _tg_send(items: list[tuple[int, str, str]]) -> list[tuple[int, str | None, str | None, str | None]]:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    out = []
    client = TelegramClient(StringSession(_session_string()), settings.tg_api_id, settings.tg_api_hash)
    async with client:
        for i, (msg_id, target, text) in enumerate(items):
            if i:
                await asyncio.sleep(random.uniform(40, 90))  # естественный темп
            try:
                m = await client.send_message(target, text)
                out.append((msg_id, str(m.id), str(m.peer_id.user_id) if hasattr(m.peer_id, "user_id") else None,
                            None))
            except Exception as exc:
                out.append((msg_id, None, None, f"{type(exc).__name__}: {exc}"[:300]))
    return out


async def _tg_fetch(peers: list[tuple[int, str, int]]) -> list[tuple[int, str, str]]:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    found = []
    client = TelegramClient(StringSession(_session_string()), settings.tg_api_id, settings.tg_api_hash)
    async with client:
        for conv_id, peer, last_id in peers:
            try:
                msgs = await client.get_messages(int(peer) if peer.isdigit() else peer, limit=20, min_id=last_id)
            except Exception:
                continue
            for m in reversed(msgs):
                if not m.out and m.message:
                    found.append((conv_id, str(m.id), m.message))
    return found


def send_approved(db: Session, log=print, max_per_run: int = 3) -> dict:
    stats = {"telegram": 0, "manual_waiting": 0, "errors": 0}
    approved = db.scalars(select(ChatMessage).join(Conversation).where(
        ChatMessage.status == "approved", ChatMessage.direction == "out").order_by(ChatMessage.created_at)).all()
    from .scoring import priority_key
    approved.sort(key=lambda m: priority_key(m.conversation.company))
    batch = []
    for m in approved:
        conv = m.conversation
        if conv.company.archived_at:
            continue
        if is_suppressed(db, conv.handle) or is_suppressed(db, conv.company.domain):
            m.status = "cancelled"
            continue
        if is_manual(conv):
            stats["manual_waiting"] += 1
            continue
        if telegram_paused(db):
            continue
        if len(batch) >= max_per_run or sent_today(db, "telegram") + len(batch) >= settings.tg_daily_limit:
            continue
        if m.kind == "greeting" and not business_hours(conv.company.country):
            continue
        batch.append(m)
    db.commit()
    if batch:
        results = asyncio.run(_tg_send([(m.id, m.conversation.peer_id or m.conversation.handle, m.text)
                                        for m in batch]))
        for msg_id, ext_id, peer, err in results:
            m = db.get(ChatMessage, msg_id)
            if err:
                stats["errors"] += 1
                log(f"Telegram {m.conversation.handle}: {err}")
                if any(k in err for k in ("PeerFlood", "FloodWait", "PEER_FLOOD", "UserRestricted")):
                    db.add(Event(kind="tg_pause", meta={"reason": err[:200]}))
                    db.commit()
                    log("Telegram ограничил аккаунт — отправка остановлена на 48 часов")
                    break
                continue
            _mark_sent(db, m, ext_id)
            if peer:
                m.conversation.peer_id = peer
            stats["telegram"] += 1
        db.commit()
    log(f"Мессенджеры: отправлено в Telegram {stats['telegram']}, ждут ручной отправки "
        f"(WhatsApp, Instagram, Facebook) {stats['manual_waiting']}" + ("" if telegram_ready() else " (Telegram не подключён — тоже вручную)"))
    return stats


def _mark_sent(db: Session, m: ChatMessage, ext_id: str | None = None) -> None:
    m.status, m.sent_at, m.external_id = "sent", utcnow(), ext_id
    conv = m.conversation
    conv.status = {"greeting": "greeting_sent", "pitch": "pitch_sent"}.get(m.kind, "talking")
    if m.kind == "greeting":
        conv.company.status = "contacted"


def mark_sent_manually(db: Session, m: ChatMessage) -> None:
    _mark_sent(db, m)
    db.commit()


def poll_telegram(db: Session, log=print) -> int:
    if not telegram_ready():
        return 0
    convs = db.scalars(select(Conversation).where(Conversation.channel == "telegram",
                                                  Conversation.status.in_(ACTIVE))).all()
    peers = []
    for c in convs:
        last = max([int(m.external_id) for m in c.messages if m.external_id and m.external_id.isdigit()] or [0])
        peers.append((c.id, c.peer_id or c.handle, last))
    if not peers:
        return 0
    found = asyncio.run(_tg_fetch(peers))
    known = {(m.conversation_id, m.external_id) for m in db.scalars(select(ChatMessage).where(
        ChatMessage.direction == "in")).all()}
    n = 0
    for conv_id, ext_id, text in found:
        if (conv_id, ext_id) in known:
            continue
        add_inbound(db, db.get(Conversation, conv_id), text, ext_id, analyze=False)
        n += 1
    db.commit()
    for conv in {db.get(Conversation, cid) for cid, _, _ in found}:
        if conv.status == "replied":
            prepare_pitch(db, conv)
    log(f"Telegram: новых ответов {n}")
    return n


# ------------------------------------------------------------------ 3. ответ лида -> анализ -> предложение

def add_inbound(db: Session, conv: Conversation, text: str, ext_id: str | None = None, analyze: bool = True) -> None:
    conv.messages.append(ChatMessage(direction="in", kind="reply", text=text, status="received",
                                     external_id=ext_id, sent_at=utcnow()))
    conv.last_inbound_at = utcnow()
    for m in conv.messages:  # не отправляем старые черновики после ответа
        if m.status in ("draft", "approved") and m.direction == "out":
            m.status = "cancelled"
    first_reply = sum(1 for m in conv.messages if m.direction == "in") == 1
    conv.status = "replied"
    if first_reply:
        db.add(Event(company_id=conv.company_id, kind="messenger_reply", meta={"channel": conv.channel}))
        conv.company.status = "replied"
    conv.company.archived_at = None  # ответ важнее архива
    db.commit()
    if analyze:
        prepare_pitch(db, conv)


def prepare_pitch(db: Session, conv: Conversation) -> None:
    result = ai.analyze_and_pitch(conv.company, _history(conv))
    conv.analysis = result
    if result.get("intent") == "stop":
        db.add(Suppression(value=conv.handle.lower(), reason="Попросил не писать (мессенджер)")) \
            if not is_suppressed(db, conv.handle) else None
        conv.status = "lost"
        conv.company.status = "unsubscribed"
    else:
        conv.status = "pitch_draft"
    kind = "pitch" if not any(m.kind == "pitch" and m.status == "sent" for m in conv.messages) else "followup"
    conv.messages.append(ChatMessage(direction="out", kind=kind, text=result.get("message", ""), status="draft"))
    db.commit()


def build_prototype(db: Session, conv: Conversation) -> None:
    conv.prototype_html = ai.build_prototype(conv.company, conv.analysis)
    db.add(Event(company_id=conv.company_id, kind="prototype_built", meta={"conversation": conv.id}))
    db.commit()


def run_cycle(db: Session, log=print) -> dict:
    return {"created": create_conversations(db, log), "sent": send_approved(db, log),
            "replies": poll_telegram(db, log)}
