"""Показатели для дашборда."""
from collections import Counter, defaultdict
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import outreach
from .models import POSITIVE_REPLIES, SIGNAL_LABELS, Company, Event, Message, Reply, Signal, Tender
from .utils import utcnow

QUALIFIED = {"queued", "contacted", "replied", "nurture", "meeting", "won", "lost", "unsubscribed",
             "linkedin_task", "manual_review"}


def _pct(a: int, b: int) -> float:
    return round(100 * a / b, 1) if b else 0.0


def _messenger_kpi(db: Session, since) -> dict:
    from .models import ChatMessage, Conversation
    greeted = {cid for (cid,) in db.execute(select(ChatMessage.conversation_id).where(
        ChatMessage.kind == "greeting", ChatMessage.status == "sent", ChatMessage.sent_at >= since)).all()}
    replied = {cid for (cid,) in db.execute(select(ChatMessage.conversation_id).where(
        ChatMessage.direction == "in", ChatMessage.sent_at >= since)).all()}
    pitched = {cid for (cid,) in db.execute(select(ChatMessage.conversation_id).where(
        ChatMessage.kind == "pitch", ChatMessage.status == "sent", ChatMessage.sent_at >= since)).all()}
    protos = db.query(Event).filter(Event.kind == "prototype_built", Event.created_at >= since).count()
    proto_views = db.query(Event).filter(Event.kind == "prototype_view", Event.created_at >= since).count()
    by_channel = {ch: n for ch, n in db.execute(select(Conversation.channel, func.count()).where(
        Conversation.id.in_(greeted)).group_by(Conversation.channel)).all()} if greeted else {}
    return {"msg_greeted": len(greeted), "msg_reply_rate": _pct(len(replied & greeted), len(greeted)),
            "msg_pitched": len(pitched), "msg_prototypes": protos, "msg_proto_views": proto_views,
            "msg_by_channel": by_channel}


ACTIONS = {
    "queued": ("Проверить и одобрить сообщение", "/review"),
    "linkedin_task": ("Ручная задача: LinkedIn или форма", None),
    "manual_review": ("Проверить вручную", None),
    "replied": ("Лид ответил — ответить", "/replies"),
    "meeting": ("Встреча — подготовить предложение", None),
}


def top_leads(db: Session, limit: int = 10) -> list[dict]:
    """Лучшие лиды, с которыми есть что делать прямо сейчас."""
    from .scoring import priority_key
    rows = db.scalars(select(Company).where(Company.status.in_(list(ACTIONS)), Company.tier.in_(["A", "B"]),
                                            Company.is_demo.is_(False))
                      .order_by(Company.score.desc()).limit(200)).all()
    rows.sort(key=priority_key)
    out = []
    for c in rows[:limit]:
        action, link = ACTIONS[c.status]
        if c.channel == "messenger" and c.status == "queued":
            action, link = "Одобрить приветствие в мессенджере", "/messengers"
        out.append({"c": c, "action": action, "link": link or f"/leads/{c.id}"})
    return out


def compute(db: Session, days: int = 30) -> dict:
    now = utcnow()
    since = now - timedelta(days=days)
    companies = db.execute(select(Company.id, Company.status, Company.tier, Company.country,
                                  Company.primary_signal, Company.created_at)).all()
    comp = {c.id: c for c in companies}
    sent_msgs = db.execute(select(Message.company_id, Message.status, Message.sent_at, Message.step)
                           .where(Message.sent_at >= since, Message.status.in_(["sent", "bounced"]))).all()
    replies = db.execute(select(Reply.company_id, Reply.category, Reply.received_at)
                         .where(Reply.received_at >= since)).all()
    events = db.execute(select(Event.company_id, Event.kind, Event.created_at)
                        .where(Event.created_at >= since)).all()

    sent = len(sent_msgs)
    bounced = sum(1 for m in sent_msgs if m.status == "bounced")
    first_touch = {m.company_id for m in sent_msgs if m.step == 1}
    real_replies = [r for r in replies if r.category not in ("bounce", "ooo")]
    replied_companies = {r.company_id for r in real_replies}
    positive_companies = {r.company_id for r in real_replies if r.category in POSITIVE_REPLIES}
    meetings = {e.company_id for e in events if e.kind == "meeting"}
    won = {e.company_id for e in events if e.kind == "won"}
    audit_views = [e for e in events if e.kind == "audit_view"]

    kpi = {
        "companies_total": len(companies),
        "companies_new": sum(1 for c in companies if c.created_at and c.created_at >= since),
        "qualified": sum(1 for c in companies if c.status in QUALIFIED),
        "contacted": len(first_touch),
        "sent": sent,
        "bounce_rate": _pct(bounced, sent),
        "reply_rate": _pct(len(replied_companies & first_touch), len(first_touch)),
        "positive": len(positive_companies),
        "positive_rate": _pct(len(positive_companies & first_touch), len(first_touch)),
        "meetings": len(meetings),
        "meeting_rate": _pct(len(meetings & first_touch), len(first_touch)),
        "won": len(won),
        "audit_views": len(audit_views),
        "audit_viewers": len({e.company_id for e in audit_views}),
        "review_queue": db.query(Message).filter(Message.status == "draft").count(),
        "tenders_new": db.query(Tender).filter(Tender.created_at >= since).count(),
        "tenders_open_fit": db.query(Tender).filter(Tender.fit >= 60, Tender.deadline >= now).count(),
        "tenders_bid": db.query(Tender).filter(Tender.status.in_(["bid", "won", "lost"])).count(),
        "funding_signals": db.query(Signal).filter(Signal.type == "funding_round", Signal.created_at >= since).count(),
        **_messenger_kpi(db, since),
        "linkedin_tasks": sum(1 for c in companies if c.status == "linkedin_task"),
    }

    # По дням
    day_keys = [(since + timedelta(days=i + 1)).date() for i in range(days)]
    daily = {d: {"sent": 0, "replies": 0, "positive": 0} for d in day_keys}
    for m in sent_msgs:
        if m.sent_at.date() in daily:
            daily[m.sent_at.date()]["sent"] += 1
    for r in real_replies:
        if r.received_at.date() in daily:
            daily[r.received_at.date()]["replies"] += 1
            if r.category in POSITIVE_REPLIES:
                daily[r.received_at.date()]["positive"] += 1
    series = {"labels": [d.strftime("%d.%m") for d in day_keys],
              "sent": [daily[d]["sent"] for d in day_keys],
              "replies": [daily[d]["replies"] for d in day_keys],
              "positive": [daily[d]["positive"] for d in day_keys]}

    # Разрезы: по главному сигналу и по стране
    def breakdown(key_fn, label_fn):
        rows = defaultdict(lambda: {"companies": 0, "contacted": 0, "replied": 0, "positive": 0, "meetings": 0})
        for c in companies:
            rows[key_fn(c)]["companies"] += 1
        for cid in first_touch:
            if cid in comp:
                rows[key_fn(comp[cid])]["contacted"] += 1
        for cid in replied_companies & first_touch:
            rows[key_fn(comp[cid])]["replied"] += 1
        for cid in positive_companies & first_touch:
            rows[key_fn(comp[cid])]["positive"] += 1
        for cid in meetings:
            if cid in comp:
                rows[key_fn(comp[cid])]["meetings"] += 1
        out = []
        for k, v in rows.items():
            v["key"], v["label"] = k, label_fn(k)
            v["reply_rate"] = _pct(v["replied"], v["contacted"])
            v["positive_rate"] = _pct(v["positive"], v["contacted"])
            out.append(v)
        return sorted(out, key=lambda r: (-r["contacted"], -r["companies"]))

    by_signal = breakdown(lambda c: c.primary_signal or "none",
                          lambda k: SIGNAL_LABELS.get(k, "Без сигнала" if k == "none" else k))
    by_country = breakdown(lambda c: c.country or "??", lambda k: k)

    funnel = [
        ("Компании в базе", kpi["companies_total"]),
        ("Прошли квалификацию", kpi["qualified"]),
        ("Получили письмо", kpi["contacted"]),
        ("Ответили", len(replied_companies & first_touch)),
        ("Позитивный ответ", len(positive_companies & first_touch)),
        ("Встреча", len(meetings)),
        ("Сделка", len(won)),
    ]
    tiers = Counter(c.tier or "—" for c in companies if c.status in QUALIFIED)
    signal_counts = Counter(t for (t,) in db.execute(select(Signal.type)).all())
    usage = outreach.mailbox_usage(db)
    boxes = [{"email": b["email"], "used": usage.get(b["email"], 0), "limit": int(b.get("daily_limit", 30))}
             for b in outreach.mailboxes()]
    reply_mix = Counter(r.category for r in replies)

    return {
        "days": days, "kpi": kpi, "series": series, "by_signal": by_signal, "by_country": by_country,
        "funnel": {"labels": [f[0] for f in funnel], "values": [f[1] for f in funnel]},
        "tiers": {k: tiers.get(k, 0) for k in ("A", "B", "C")},
        "signals": [{"type": k, "label": SIGNAL_LABELS.get(k, k), "count": v} for k, v in signal_counts.most_common()],
        "mailboxes": boxes, "reply_mix": dict(reply_mix),
    }


def hot_now(db: Session, limit: int = 8) -> list[dict]:
    """Кому написать прямо сейчас: лид ответил или только что смотрел наш аудит / прототип."""
    since = utcnow() - timedelta(days=7)
    out = []
    replied = db.scalars(select(Company).where(Company.status == "replied", Company.is_demo.is_(False))
                         .order_by(Company.updated_at.desc()).limit(20)).all()
    for c in replied:
        answered = any(m.kind == "reply" and m.status == "sent" for m in c.messages)
        if answered:
            continue
        draft = any(m.kind == "reply" and m.status == "draft" for m in c.messages)
        out.append({"c": c, "why": "Ответил на письмо" + (" — черновик ответа готов" if draft else ""),
                    "link": "/review" if draft else f"/leads/{c.id}", "action": "Ответить"})
    engaged = db.scalars(select(Company).where(Company.engaged_at >= since, Company.is_demo.is_(False),
                                               Company.status.notin_(["won", "lost", "unsubscribed", "replied"]))
                         .order_by(Company.engaged_at.desc()).limit(20)).all()
    for c in engaged:
        out.append({"c": c, "why": f"Смотрел аудит или прототип {c.engaged_at:%d.%m %H:%M} UTC",
                    "link": f"/leads/{c.id}", "action": "Написать сейчас"})
    return out[:limit]


def niche_breakdown(db: Session) -> list[dict]:
    """Ниши: сколько лидов, их качество и как на них отвечают."""
    from . import learning, niches
    learned = learning.compute(db).get("niche", {})
    rows = db.execute(select(Company.niche, Company.fit, Company.tier).where(Company.is_demo.is_(False))).all()
    agg: dict[str, dict] = defaultdict(lambda: {"companies": 0, "analyzed": 0, "fit_sum": 0, "ab": 0})
    for niche, fit, tier in rows:
        a = agg[niche or "unknown"]
        a["companies"] += 1
        if fit is not None:
            a["analyzed"] += 1
            a["fit_sum"] += fit
            a["ab"] += 1 if tier in ("A", "B") else 0
    out = []
    for key, a in agg.items():
        l = learned.get(key, {})
        out.append({"key": key, "label": niches.label(key) if key != "unknown" else "Не определена",
                    "weight": niches.base_weight(key) if key != "unknown" else None,
                    "companies": a["companies"], "analyzed": a["analyzed"],
                    "fit": round(a["fit_sum"] / a["analyzed"]) if a["analyzed"] else None,
                    "ab_share": _pct(a["ab"], a["analyzed"]), "contacted": l.get("contacted", 0),
                    "success": l.get("success", 0), "mult": l.get("mult", 1.0)})
    return sorted(out, key=lambda r: (-(r["weight"] or 0), -r["companies"]))


def speed_to_lead(db: Session, days: int = 90) -> dict:
    """Как быстро мы отвечаем на позитивные ответы: от их письма до нашего ответа."""
    since = utcnow() - timedelta(days=days)
    reps = db.scalars(select(Reply).where(Reply.received_at >= since,
                                          Reply.category.in_(list(POSITIVE_REPLIES)))).all()
    hours, waiting = [], 0
    for r in reps:
        ours = [m.sent_at for m in r.company.messages if m.kind == "reply" and m.sent_at and m.sent_at >= r.received_at]
        if ours:
            hours.append((min(ours) - r.received_at).total_seconds() / 3600)
        elif utcnow() - r.received_at > timedelta(hours=4):
            waiting += 1
    hours.sort()
    median = round(hours[len(hours) // 2], 1) if hours else None
    return {"replies": len(reps), "answered": len(hours), "median_hours": median, "waiting_over_4h": waiting}


TASK_STATUSES = ["linkedin_task", "queued", "manual_review", "contacted"]


def manual_sent_today(db: Session) -> int:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return db.query(Event).filter(Event.kind == "manual_sent", Event.created_at >= start).count()


def task_list(db: Session, limit: int = 15) -> list[dict]:
    """Ручные задачи по приоритету: кому, как связаться, что написать. Контакт без ответа 7+ дней
    возвращается в список как повторное касание."""
    from . import scoring
    from .models import Social
    rows = db.scalars(select(Company).where(Company.status.in_(TASK_STATUSES), Company.tier.in_(["A", "B"]),
                                            Company.is_demo.is_(False))
                      .order_by(Company.score.desc()).limit(300)).all()
    week_ago = utcnow() - timedelta(days=7)
    last_touch = dict(db.execute(select(Event.company_id, func.max(Event.created_at))
                                 .where(Event.kind == "manual_sent").group_by(Event.company_id)).all())
    out = []
    for c in sorted(rows, key=scoring.priority_key):
        touched = last_touch.get(c.id)
        if c.status == "contacted" and (not touched or touched > week_ago):
            continue  # уже написали, ждём ответа
        b = c.brief or {}
        brand = b.get("brand_name") or c.name or c.domain
        owner = b.get("owner_name")
        socials = list(c.socials)
        people = [s for s in socials if s.kind == "linkedin" and "in/" in (s.handle or "")]
        company_li = next((s for s in socials if s.kind == "linkedin" and "company/" in (s.handle or "")), None)
        mm = b.get("manual_message") or {}
        draft = next((m for m in c.messages if m.status in ("draft", "approved") and m.kind != "reply"), None)
        out.append({
            "c": c, "brand": brand, "owner": owner, "touched": touched,
            "why": (scoring.explain(c) or [""])[:2],
            "people": [{"url": s.url or f"https://www.linkedin.com/{s.handle}", "handle": s.handle} for s in people[:2]],
            "company_li": (company_li.url or f"https://www.linkedin.com/{company_li.handle}") if company_li else None,
            "search": "https://www.linkedin.com/search/results/people/?keywords="
                      + quote(f"{owner or ''} {brand} {'' if owner else 'founder'}".strip()),
            "emails": [ct.email for ct in c.contacts if ct.mx_ok is not False][:3],
            "form": (c.audit or {}).get("contact_form"),
            "messengers": [s for s in socials if s.kind in ("instagram", "facebook", "whatsapp", "telegram")][:3],
            "note": b.get("linkedin_note"),
            "email_text": (f"{draft.subject}\n\n{draft.body}" if draft else
                           (f"{mm.get('subject', '')}\n\n{mm.get('body', '')}" if mm else None)),
        })
        if len(out) >= limit:
            break
    return out
