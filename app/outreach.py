"""Отправка писем (SMTP) и разбор входящих ответов (IMAP).

По умолчанию DRY_RUN=true: письма помечаются отправленными, но реально не уходят.
"""
import email
import email.header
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
    return f"{settings.prospect_base_url or settings.public_base_url}/u/{token}"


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
    """Отправляем утром по времени получателя (7–10: пик ответов около 7 утра, Smartlead 2026), только в будни."""
    tz = ZoneInfo(COUNTRY_TZ.get((country or "").upper(), "UTC"))
    local = utcnow().replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    if (country or "").upper() == "US" and _quiet_period(local):
        return False
    if (local.month == 12 and local.day >= 20) or (local.month == 1 and local.day <= 6):
        return False
    return local.weekday() < 5 and 7 <= local.hour < 10


def mailboxes() -> list[dict]:
    return settings.mailboxes or ([DRY_MAILBOX] if settings.dry_run else [])


def mailbox_usage(db: Session) -> dict[str, int]:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.execute(select(Message.mailbox, func.count()).where(
        Message.sent_at >= start, Message.status.in_(["sent", "bounced"])).group_by(Message.mailbox)).all()
    return {m or "": n for m, n in rows}


def _first_real_send(db: Session) -> dict[str, object]:
    rows = db.execute(select(Message.mailbox, func.min(Message.sent_at)).where(
        Message.status.in_(["sent", "bounced"]), Message.mailbox.is_not(None),
        func.coalesce(Message.smtp_message_id, "").notlike("<dry-%")).group_by(Message.mailbox)).all()
    return {m: d for m, d in rows if d}


def warmup_day(db: Session, box: dict, first: dict | None = None) -> int | None:
    """Какой по счёту день ящик работает: от даты warmup_start в MAILBOXES_JSON или от первого реального письма.
    None — ящик ещё ничего не отправлял (сегодня будет день 0)."""
    from datetime import date
    start = box.get("warmup_start")
    if start:
        try:
            return max(0, (utcnow().date() - date.fromisoformat(str(start)[:10])).days)
        except ValueError:
            pass
    first = _first_real_send(db) if first is None else first
    d = first.get(box["email"])
    return (utcnow().date() - d.date()).days if d else None


def effective_limit(db: Session, box: dict, first: dict | None = None) -> int:
    """Дневной лимит с учётом прогрева: 1-я неделя 5 писем, 2-я 10, 3-я 20, дальше — daily_limit ящика."""
    limit = int(box.get("daily_limit", 30))
    if not settings.warmup or box["email"] == DRY_MAILBOX["email"] or box.get("warmed"):
        return limit
    day = warmup_day(db, box, first) or 0
    week = day // 7
    if week < len(settings.warmup_steps):
        return min(limit, settings.warmup_steps[week])
    return limit


def mailbox_status(db: Session) -> list[dict]:
    usage, paused, first = mailbox_usage(db), paused_mailboxes(db), _first_real_send(db)
    out = []
    for b in mailboxes():
        day = warmup_day(db, b, first)
        lim = effective_limit(db, b, first)
        full = int(b.get("daily_limit", 30))
        out.append({"email": b["email"], "daily_limit": full, "limit": lim, "used": usage.get(b["email"], 0),
                    "warming": lim < full, "day": day, "paused": paused.get(b["email"])})
    return out


def paused_mailboxes(db: Session) -> dict[str, float]:
    """Ящики с недоставкой больше 2% за 7 дней (от 50 писем) — пауза, иначе страдает репутация домена."""
    since = utcnow() - timedelta(days=7)
    rows = db.execute(select(Message.mailbox, Message.status).where(
        Message.sent_at >= since, Message.status.in_(["sent", "bounced"]))).all()
    stats: dict[str, list[int]] = {}
    for box, status in rows:
        s = stats.setdefault(box or "", [0, 0])
        s[0] += 1
        s[1] += 1 if status == "bounced" else 0
    return {b: round(100 * bad / n, 1) for b, (n, bad) in stats.items() if n >= 50 and bad / n > 0.02}


def _pick_mailbox(db: Session, company: Company) -> dict | None:
    usage = mailbox_usage(db)
    paused = paused_mailboxes(db)
    # Один ящик на всю цепочку — follow-up уходит из того же ящика
    previous = next((m.mailbox for m in company.messages if m.mailbox and m.status == "sent"), None)
    boxes = mailboxes()
    first = _first_real_send(db)
    if previous:
        boxes = [b for b in boxes if b["email"] == previous] or boxes
    for b in boxes:
        if b["email"] in paused:
            continue
        if usage.get(b["email"], 0) < effective_limit(db, b, first):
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
    return ai.template_followup(step)


def review_url(company: Company) -> str | None:
    """Ссылка на мини-аудит для писем — только со своего домена: *.onrender.com в письме вредит доставке."""
    if not settings.prospect_base_url:
        return None
    return f"{settings.prospect_base_url}/a/{company.audit_token}"


def _sequence_first(company: Company, m: Message) -> Message | None:
    """Первое письмо текущей цепочки (при повторном заходе цепочек несколько)."""
    firsts = [x for x in company.messages if x.step == 1 and x.id != m.id and x.sent_at]
    firsts.sort(key=lambda x: x.sent_at)
    return firsts[-1] if firsts else None


def _render_followup(m: Message) -> None:
    """Follow-up пишется в момент отправки: с новой пользой, а не «просто напоминаю»."""
    company = m.company
    first = _sequence_first(company, m)
    brief = company.brief or {}
    _, cases = ai.load_profile()
    case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
    last = m.step >= len(settings.followup_days) + 1
    data = ai.write_followup(company, brief, None, m.step, first.body if first else "", None, last)
    body = (data.get("body") or "").strip()
    if body and data.get("model") != "template":
        url = review_url(company)
        verdict = ai.judge({"subject": m.subject, "body": body.replace(url, "") if url else body}, brief, case,
                           followup_of=first.body if first else None, step=m.step)
        if not verdict.get("pass") or int(verdict.get("score", 0)) < settings.judge_threshold:
            body, data["model"] = "", "template"
        else:
            m.judge_score, m.judge_notes = int(verdict.get("score", 0)), "; ".join(verdict.get("issues", []))
    m.body = body or ai.template_followup(m.step, last)
    m.model = data.get("model") or "template"


def send_due(db: Session, log=print, ignore_hours: bool = False, only_ids: list[int] | None = None) -> dict:
    stats = {"sent": 0, "skipped": 0}
    stmt = select(Message).where(Message.status == "approved", Message.due_at <= utcnow())
    if only_ids:
        stmt = stmt.where(Message.id.in_(only_ids))
    due = db.scalars(stmt.order_by(Message.due_at)).all()
    from .scoring import priority_key
    due.sort(key=lambda m: priority_key(m.company))
    for m in due:
        company, contact = m.company, m.contact
        if company.archived_at:
            continue
        db.expire(company, ["messages", "replies"])
        is_reply = m.kind == "reply"
        closed = ("lost", "unsubscribed", "archived", "ignored", "won") if is_reply else ("replied", "lost", "unsubscribed", "archived", "ignored", "won",
                                                                   "meeting")
        if contact is None or is_suppressed(db, contact.email) or company.status in closed:
            m.status = "cancelled"
            continue
        if not ignore_hours and not is_reply and not business_hours(company.country):
            stats["skipped"] += 1
            continue
        box = _pick_mailbox(db, company)
        if box is None:
            log("Дневные лимиты ящиков исчерпаны")
            break
        if is_reply:
            last_in = max((r for r in company.replies if r.header_id), key=lambda r: r.received_at, default=None)
            in_reply_to = last_in.header_id if last_in else None
            subject = m.subject
        else:
            prev = next((p for p in sorted(company.messages, key=lambda x: x.sent_at or utcnow(), reverse=True)
                         if p.step == m.step - 1 and p.smtp_message_id), None)
            in_reply_to = prev.smtp_message_id if prev else None
            first = _sequence_first(company, m)
            base = re.sub(r"^(?:re:\s*)+", "", (first or m).subject or "", flags=re.I)
            subject = m.subject if m.step == 1 else f"Re: {base}"
            if m.kind == "followup" and m.model == "pending":
                _render_followup(m)
        try:
            if settings.dry_run or box is DRY_MAILBOX:
                msg_id = f"<dry-{m.id}@localhost>"
            else:
                msg_id = _smtp_send(box, contact.email, subject, m.body + "\n" + footer(box), in_reply_to)
        except Exception as exc:
            log(f"Ошибка отправки {contact.email}: {exc}")
            continue
        m.status, m.sent_at, m.mailbox, m.smtp_message_id = "sent", utcnow(), box["email"], msg_id
        m.subject = subject
        stats["sent"] += 1
        if is_reply:
            db.commit()
            continue
        company.status = "contacted"
        if m.step <= len(settings.followup_days):
            delay = settings.followup_days[m.step - 1] if m.step == 1 else (
                settings.followup_days[m.step - 1] - settings.followup_days[m.step - 2])
            pending = settings.ai_followups and settings.ai_enabled
            db.add(Message(company_id=company.id, contact_id=contact.id, step=m.step + 1, subject=subject,
                           kind="followup", variant=m.variant,
                           body="" if pending else followup_body(m.step + 1),
                           model="pending" if pending else "template", status="approved",
                           judge_score=100, signal_type=m.signal_type,
                           due_at=m.sent_at + timedelta(days=delay)))
        db.commit()
    db.commit()
    log(f"Отправка: отправлено {stats['sent']}, отложено до рабочих часов {stats['skipped']}"
        + (" (DRY RUN — реально ничего не ушло)" if settings.dry_run else ""))
    return stats


def apply_reply(db: Session, company: Company, from_email: str, text: str, message: Message | None,
                subject: str | None = None, header_id: str | None = None) -> Reply:
    """Классифицирует ответ и выполняет безопасные действия."""
    result = ai.classify_reply(text)
    cat = result.get("category", "question")
    reply = Reply(company_id=company.id, message_id=message.id if message else None, from_email=from_email,
                  body=text[:10000], category=cat, summary=result.get("summary"),
                  subject=(subject or "")[:300] or None, header_id=(header_id or "")[:300] or None)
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
    if cat == "not_now" and result.get("return_date"):
        audit = dict(company.audit or {})
        audit["return_date"] = result["return_date"]
        company.audit = audit
    db.commit()
    if cat in ("interested", "question", "referral"):
        draft_reply_message(db, company, reply, message)
        from . import notify
        label = {"interested": "Интерес", "question": "Вопрос", "referral": "Переадресовал"}[cat]
        notify.lead_alert(db, company, "reply", f"Ответ на письмо — {label}: {company.name}\n"
                                                f"{(result.get('summary') or text[:200])}\n"
                                                f"Черновик ответа: {settings.public_base_url}/review",
                          cooldown_hours=1)
    return reply


def draft_reply_message(db: Session, company: Company, reply: Reply, last: Message | None) -> Message | None:
    """Черновик ответа лиду: AI отвечает на его вопрос и предлагает созвон; уходит после одобрения в /review."""
    contact = db.scalar(select(Contact).where(Contact.company_id == company.id,
                                              Contact.email == (reply.from_email or "").lower()))
    contact = contact or (last.contact if last else None)
    if contact is None:
        return None
    brief = company.brief or {}
    _, cases = ai.load_profile()
    case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
    data = ai.draft_reply(company, brief, case, reply.body or "", last.body if last else None, reply.category)
    subj = reply.subject or (last.subject if last else "") or ""
    subject = subj if subj.lower().startswith("re:") else f"Re: {subj}".strip()
    step = max((m.step or 0) for m in company.messages) + 1 if company.messages else 1
    msg = Message(company_id=company.id, contact_id=contact.id, step=step, kind="reply", subject=subject[:300],
                  body=data.get("body", ""), model=data.get("model"), status="draft", judge_score=None,
                  judge_notes="Ответ на письмо лида — проверьте и отправьте", signal_type="reply", due_at=utcnow())
    db.add(msg)
    db.commit()
    return msg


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
                subject = str(email.header.make_header(email.header.decode_header(msg.get("Subject", ""))))
                header_id = msg.get("Message-ID")
                if sender.startswith(("mailer-daemon", "postmaster")):
                    stats["bounces"] += _handle_bounce(db, text)
                    continue
                contact = db.scalar(select(Contact).where(Contact.email == sender))
                if contact is None:
                    continue
                last = db.scalar(select(Message).where(Message.contact_id == contact.id, Message.status == "sent")
                                 .order_by(Message.sent_at.desc()))
                contact.company.archived_at = None  # ответ важнее архива: возвращаем лид на дашборд
                apply_reply(db, contact.company, sender, text, last, subject, header_id)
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
