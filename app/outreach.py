"""Отправка писем (SMTP) и разбор входящих ответов (IMAP).

По умолчанию DRY_RUN=true: письма помечаются отправленными, но реально не уходят.
"""
import email
import imaplib
import re
import smtplib
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ai
from .collectors.common import is_suppressed
from .config import settings
from .models import Company, Contact, Event, Message, Reply, Suppression
from .utils import utcnow

COUNTRY_TZ = {"US": "America/New_York", "CA": "America/Toronto", "GB": "Europe/London",
              "AU": "Australia/Sydney", "FR": "Europe/Paris", "NL": "Europe/Amsterdam",
              "SE": "Europe/Stockholm", "FI": "Europe/Helsinki"}
DRY_MAILBOX = {"email": "dry-run@localhost", "daily_limit": 30}


def unsubscribe_url(email_addr: str) -> str:
    from itsdangerous import URLSafeSerializer
    token = URLSafeSerializer(settings.secret_key, salt="unsubscribe").dumps(email_addr.lower())
    return f"{settings.public_base_url}/u/{token}"


def sender_of(box: dict | None) -> tuple[str, str]:
    """У каждого ящика может быть свой человек: {"name": "...", "title": "..."} в MAILBOXES_JSON."""
    box = box or {}
    return box.get("name") or settings.sender_name, box.get("title") or settings.sender_title


def footer(box: dict | None = None) -> str:
    name, title = sender_of(box)
    lines = ["", "--", f"{name}, {title}",
             f"{settings.company_name} · {settings.company_site}", settings.company_address]
    lines.append('Not relevant? Reply "stop" and we\'ll delete your details and never email you again.')
    if settings.privacy_url:
        lines.append(f"How we handle data: {settings.privacy_url}")
    elif settings.inline_privacy:
        lines += ["", privacy_notice()]
    else:
        lines.append("We found this address on your company's public website.")
    return "\n".join(lines)


def privacy_notice() -> str:
    """Короткое уведомление по GDPR ст. 14: кто, откуда, зачем, основание, срок, кому, права, жалоба."""
    return (f"Privacy: {settings.company_legal_name} (Tallinn, Estonia) is the controller of your business "
            "contact details, which we took from your company's public website to offer services relevant to "
            "your role (legitimate interest, GDPR Art. 6(1)(f)). We keep them for up to 12 months, share them "
            "only with our email, hosting and AI service providers, and never sell them. You can ask for access, correction "
            f"or deletion, or object at any time by replying or writing to {settings.privacy_email}. You may "
            "also complain to the Estonian Data Protection Inspectorate (aki.ee). Full notice on request.")


def _quiet_period(local) -> bool:
    """Неделя Дня благодарения в США и 20 декабря – 6 января везде: ответов почти нет, жалоб больше."""
    if (local.month == 12 and local.day >= 20) or (local.month == 1 and local.day <= 6):
        return True
    if local.month == 11:
        first_thu = 1 + (3 - local.replace(day=1).weekday()) % 7
        thanksgiving = first_thu + 21
        return thanksgiving - 3 <= local.day <= thanksgiving + 1
    return False


def business_hours(country: str | None) -> bool:
    """Отправляем утром по времени получателя (8–11, по исследованиям лучшее окно), только в будни."""
    tz = ZoneInfo(COUNTRY_TZ.get((country or "").upper(), "UTC"))
    local = utcnow().replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    if (country or "").upper() == "US" and _quiet_period(local):
        return False
    if (local.month == 12 and local.day >= 20) or (local.month == 1 and local.day <= 6):
        return False
    return local.weekday() < 5 and 8 <= local.hour < 11


def mailboxes() -> list[dict]:
    return settings.mailboxes or ([DRY_MAILBOX] if settings.dry_run else [])


def mailbox_usage(db: Session) -> dict[str, int]:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.execute(select(Message.mailbox, func.count()).where(
        Message.sent_at >= start, Message.status.in_(["sent", "bounced"])).group_by(Message.mailbox)).all()
    return {m or "": n for m, n in rows}


def _pick_mailbox(db: Session, company: Company) -> dict | None:
    usage = mailbox_usage(db)
    # Один ящик на всю цепочку — follow-up уходит из того же ящика
    previous = next((m.mailbox for m in company.messages if m.mailbox and m.status == "sent"), None)
    boxes = mailboxes()
    if previous:
        boxes = [b for b in boxes if b["email"] == previous] or boxes
    for b in boxes:
        if usage.get(b["email"], 0) < int(b.get("daily_limit", 30)):
            return b
    return None


def _smtp_send(box: dict, to: str, subject: str, body: str, in_reply_to: str | None) -> str:
    msg = EmailMessage()
    msg["From"] = formataddr((sender_of(box)[0], box["email"]))
    msg["To"] = to
    msg["Subject"] = subject
    msg_id = make_msgid(domain=box["email"].split("@")[1])
    msg["Message-ID"] = msg_id
    msg["List-Unsubscribe"] = f"<{unsubscribe_url(to)}>, <mailto:{box['email']}?subject=unsubscribe>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    port = int(box.get("smtp_port", 587))
    if port == 465:
        server = smtplib.SMTP_SSL(box["smtp_host"], port, timeout=30)
    else:
        server = smtplib.SMTP(box["smtp_host"], port, timeout=30)
        server.starttls()
    with server:
        server.login(box.get("user", box["email"]), box["password"])
        server.send_message(msg)
    return msg_id


def followup_body(step: int) -> str:
    if step == 2:
        return "Just bumping this in case it got buried. Happy to send the short breakdown if it's useful."
    return "Last note from me — if this isn't a priority right now, no worries. Should I check back next quarter?"


def send_due(db: Session, log=print, ignore_hours: bool = False) -> dict:
    stats = {"sent": 0, "skipped": 0}
    due = db.scalars(select(Message).where(Message.status == "approved", Message.due_at <= utcnow())
                     .order_by(Message.due_at)).all()
    from .scoring import priority_key
    due.sort(key=lambda m: priority_key(m.company))
    for m in due:
        company, contact = m.company, m.contact
        if contact is None or is_suppressed(db, contact.email) or company.status in ("replied", "lost",
                                                                                     "unsubscribed", "won"):
            m.status = "cancelled"
            continue
        if not ignore_hours and not business_hours(company.country):
            stats["skipped"] += 1
            continue
        box = _pick_mailbox(db, company)
        if box is None:
            log("Дневные лимиты ящиков исчерпаны")
            break
        prev = next((p for p in company.messages if p.step == m.step - 1 and p.smtp_message_id), None)
        subject = m.subject if m.step == 1 else f"Re: {company.messages[0].subject}"
        try:
            if settings.dry_run or box is DRY_MAILBOX:
                msg_id = f"<dry-{m.id}@localhost>"
            else:
                msg_id = _smtp_send(box, contact.email, subject, m.body + "\n" + footer(box),
                                    prev.smtp_message_id if prev else None)
        except Exception as exc:
            log(f"Ошибка отправки {contact.email}: {exc}")
            continue
        m.status, m.sent_at, m.mailbox, m.smtp_message_id = "sent", utcnow(), box["email"], msg_id
        company.status = "contacted"
        stats["sent"] += 1
        if m.step <= len(settings.followup_days):
            delay = settings.followup_days[m.step - 1] if m.step == 1 else (
                settings.followup_days[m.step - 1] - settings.followup_days[m.step - 2])
            db.add(Message(company_id=company.id, contact_id=contact.id, step=m.step + 1, subject=subject,
                           body=followup_body(m.step + 1), model="template", status="approved",
                           judge_score=100, signal_type=m.signal_type,
                           due_at=m.sent_at + timedelta(days=delay)))
        db.commit()
    db.commit()
    log(f"Отправка: отправлено {stats['sent']}, отложено до рабочих часов {stats['skipped']}"
        + (" (DRY RUN — реально ничего не ушло)" if settings.dry_run else ""))
    return stats


def apply_reply(db: Session, company: Company, from_email: str, text: str, message: Message | None) -> Reply:
    """Классифицирует ответ и выполняет безопасные действия."""
    result = ai.classify_reply(text)
    cat = result.get("category", "question")
    reply = Reply(company_id=company.id, message_id=message.id if message else None, from_email=from_email,
                  body=text[:10000], category=cat, summary=result.get("summary"))
    db.add(reply)
    pending = [m for m in company.messages if m.status in ("draft", "approved")]
    if cat == "ooo":
        for m in pending:  # сдвигаем цепочку на неделю
            m.due_at = (m.due_at or utcnow()) + timedelta(days=7)
    else:
        for m in pending:
            m.status = "cancelled"
    if cat in ("unsubscribe", "negative"):
        if not is_suppressed(db, from_email):
            db.add(Suppression(value=from_email.lower(), reason=f"Ответ: {cat}"))
        company.status = "unsubscribed" if cat == "unsubscribe" else "lost"
    elif cat == "not_now":
        company.status = "nurture"
    elif cat in ("interested", "question", "referral"):
        company.status = "replied"
        db.add(Event(company_id=company.id, kind="positive_reply", meta={"category": cat}))
        ref = result.get("referral_email")
        if ref and "@" in ref and not any(c.email == ref.lower() for c in company.contacts):
            company.contacts.append(Contact(email=ref.lower(), source_url="referral in reply"))
    db.commit()
    return reply


def poll_replies(db: Session, log=print) -> dict:
    stats = {"replies": 0, "bounces": 0}
    for box in settings.mailboxes:
        if not box.get("imap_host"):
            continue
        try:
            imap = imaplib.IMAP4_SSL(box["imap_host"], int(box.get("imap_port", 993)))
            imap.login(box.get("user", box["email"]), box["password"])
            imap.select("INBOX")
            _, data = imap.search(None, "UNSEEN")
            for num in data[0].split():
                _, msg_data = imap.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(msg_data[0][1])
                sender = parseaddr(msg.get("From", ""))[1].lower()
                text = _plain_text(msg)
                if sender.startswith(("mailer-daemon", "postmaster")):
                    stats["bounces"] += _handle_bounce(db, text)
                    continue
                contact = db.scalar(select(Contact).where(Contact.email == sender))
                if contact is None:
                    continue
                last = db.scalar(select(Message).where(Message.contact_id == contact.id, Message.status == "sent")
                                 .order_by(Message.sent_at.desc()))
                apply_reply(db, contact.company, sender, text, last)
                stats["replies"] += 1
            imap.logout()
        except Exception as exc:
            log(f"IMAP {box['email']}: ошибка {exc}")
    log(f"Входящие: ответов {stats['replies']}, недоставок {stats['bounces']}")
    return stats


def _plain_text(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        return ""
    return msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")


def _handle_bounce(db: Session, text: str) -> int:
    for addr in set(re.findall(r"[\w.+-]+@[\w.-]+\.\w+", text)):
        contact = db.scalar(select(Contact).where(Contact.email == addr.lower()))
        if not contact:
            continue
        m = db.scalar(select(Message).where(Message.contact_id == contact.id, Message.status == "sent")
                      .order_by(Message.sent_at.desc()))
        if m:
            m.status = "bounced"
            db.add(Reply(company_id=contact.company_id, message_id=m.id, from_email=addr, body=text[:2000],
                         category="bounce", summary="Письмо не доставлено"))
            if not is_suppressed(db, addr):
                db.add(Suppression(value=addr.lower(), reason="bounce"))
            db.commit()
            return 1
    return 0
