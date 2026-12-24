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
    boxes = outreach.mailbox_status(db)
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
                                               Company.status.notin_(["won", "lost", "unsubscribed", "archived", "ignored", "replied"]))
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


TASK_STATUSES = ["linkedin_task", "queued", "manual_review", "contacted", "awaiting", "replied"]


def threads(db: Session, ids: list[int]) -> dict[int, dict[str, list]]:
    """{компания: {канал: [сообщения переписки по порядку]}}"""
    from .models import ThreadMessage
    out: dict[int, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    if not ids:
        return out
    for m in db.scalars(select(ThreadMessage).where(ThreadMessage.company_id.in_(ids))
                        .order_by(ThreadMessage.created_at, ThreadMessage.id)):
        out[m.company_id][m.channel].append(m)
    return out


def manual_sent_today(db: Session) -> int:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return db.query(Event).filter(Event.kind == "manual_sent", Event.created_at >= start).count()


def channel_touches(db: Session, ids: list[int], kind: str = "manual_sent") -> dict[int, dict[str, object]]:
    """{компания: {канал: дата последнего события}} — ручные отправки или «контакт не найден»."""
    out: dict[int, dict[str, object]] = defaultdict(dict)
    if not ids:
        return out
    for cid, meta, at in db.execute(select(Event.company_id, Event.meta, Event.created_at).where(
            Event.kind == kind, Event.company_id.in_(ids))).all():
        ch = (meta or {}).get("channel") or "manual"
        if ch not in out[cid] or at > out[cid][ch]:
            out[cid][ch] = at
    return out


def _messenger_ok(c) -> bool:
    from .messenger import messenger_allowed
    try:
        return bool(messenger_allowed(c)[0])
    except Exception:
        return False


def _group(c, chs: list[dict], now) -> int:
    from . import channels
    usable = [ch for ch in chs if _messenger_ok(c) or ch["kind"] not in ("whatsapp", "telegram")]
    acted_today = any((ch.get("not_found_at") and ch["not_found_at"].date() == now.date())
                      or (ch.get("sent_at") and ch["sent_at"].date() == now.date()) for ch in chs)
    if acted_today:
        return channels.priority_group(usable)
    live = [ch for ch in usable if not ch.get("not_found_at")]
    if not any(not ch.get("not_found_at") for ch in chs):
        return 5
    return channels.priority_group(live)


def _owner(c) -> str | None:
    from .people import best
    p = best(c)
    if not p:
        return None
    return p["name"] + (f" ({p['title']})" if p.get("title") and p["title"] != "owner / founder" else "")


def task_list(db: Session, limit: int = 20, only_ids: list[int] | None = None) -> list[dict]:
    """Ручные задачи: сначала лиды с WhatsApp/Telegram, потом Facebook/Instagram, LinkedIn, email.
    Лид после отправки остаётся в списке с отметкой, что сделано; через 7 дней — «повторное касание»."""
    from . import channels, scoring
    stmt = select(Company).where(Company.is_demo.is_(False))
    if only_ids is not None:
        stmt = stmt.where(Company.id.in_(only_ids))
    else:
        stmt = stmt.where(Company.status.in_(TASK_STATUSES), Company.tier.in_(["A", "B"]),
                          Company.campaign.is_(None))
    from sqlalchemy.orm import configure_mappers, selectinload
    configure_mappers()
    stmt = stmt.options(selectinload(Company.socials), selectinload(Company.contacts), selectinload(Company.notes))
    rows = db.scalars(stmt.order_by(Company.score.desc()).limit(300 if only_ids is None else 2000)).all()
    touches = channel_touches(db, [c.id for c in rows])
    missing = channel_touches(db, [c.id for c in rows], "contact_not_found")
    thr = threads(db, [c.id for c in rows])
    from .models import Shot
    shot_meta = {s.company_id: {"kind": s.kind, "label": s.label, "url": s.url or f"/leads/{s.company_id}/shot.jpg"}
                 for s in db.execute(select(Shot.company_id, Shot.kind, Shot.label, Shot.url).where(
                     Shot.company_id.in_([c.id for c in rows]), (Shot.url.is_not(None)) | (Shot.data.is_not(None))))}
    now = utcnow()
    items = []
    for c in rows:
        b = c.brief or {}
        chs = channels.available(c)
        # В ручных задачах — только лиды, где найден контакт ЛПРа (лучше соцсеть или мессенджер)
        if only_ids is None and not channels.has_dm(chs):
            continue
        msgs = dict(b.get("msgs") or {})
        if not msgs.get("linkedin") and b.get("linkedin_note"):
            msgs["linkedin"] = b["linkedin_note"]
        done = touches.get(c.id, {})
        last = max(done.values()) if done else None
        for ch in chs:
            ch["text"] = msgs.get(ch["kind"]) or (msgs.get("email") if ch["kind"] == "form" else None)
            ch["sent_at"] = done.get(ch["kind"])
            nf = missing.get(c.id, {}).get(ch["kind"])
            ch["not_found_at"] = nf if nf and not (ch["sent_at"] and ch["sent_at"] > nf) else None
            th = thr.get(c.id, {}).get(ch["kind"], [])
            ch["thread"] = [m for m in th if m.status != "draft"]
            ch["draft"] = next((m for m in reversed(th) if m.status == "draft"), None)
            if ch["draft"]:
                subj = (msgs.get("email_subjects") or [msgs.get("email_subject") or "your product"])[0]
                ch["draft_url"] = (channels.mailto(ch["handle"], "Re: " + subj, ch["draft"].text)
                                   if ch["kind"] == "email" else ch["url"])
            if ch["kind"] == "email" and ch["text"]:
                ch["subjects"] = msgs.get("email_subjects") or ([msgs["email_subject"]] if msgs.get("email_subject") else [])
                ch["url"] = channels.mailto(ch["handle"], (ch["subjects"] or [None])[0], ch["text"])
        fu = b.get("msgs_fu") or {}
        has_draft = any(ch.get("draft") for ch in chs)
        # «Жду ответа»: лида нет на дашборде, он на вкладке /awaiting
        if c.status == "awaiting" and only_ids is None:
            continue
        # «Ответил» — на дашборде, только пока ждёт нашего ответа (есть черновик)
        if c.status == "replied" and only_ids is None and not has_draft:
            continue
        if last and now - last > timedelta(days=7):
            for ch in chs:
                if fu.get(ch["kind"]):
                    ch["text"], ch["is_followup"] = fu[ch["kind"]], True
        items.append({
            "shot": shot_meta.get(c.id),
            "shot_used": bool((b.get("msgs") or {}).get("shot_used")),
            "has_fu": bool(fu),
            "c": c, "brand": b.get("brand_name") or c.name or c.domain, "owner": _owner(c),
            "why": (scoring.explain(c) or [""])[:2], "channels": chs, "kinds": {ch["kind"] for ch in chs},
            # каналы, где контакт не найден, не поднимают лида; все не найдены — в конец списка.
            # Но в день действия лид стоит на месте с отметкой, чтобы не пропадать из виду.
            "group": -1 if has_draft else _group(c, chs, now),
            "has_draft": has_draft,
            "all_not_found": bool(chs) and all(ch["not_found_at"] for ch in chs),
            "last": last,
            "done_today": bool(last and last.date() == now.date()),
            "followup": bool(last and now - last > timedelta(days=7)),
            "has_msgs": bool(b.get("msgs")),
        })
    items.sort(key=lambda t: (t["group"], scoring.priority_key(t["c"])))
    return items[:limit]


def dm_research(db: Session, limit: int = 15) -> list[dict]:
    """Лучшие лиды без прямого контакта ЛПРа: найдите профиль вручную (поиск LinkedIn/Google) и вставьте
    ссылку — лид сразу попадёт в задачи. Помеченные «нет ЛПР» не показываем."""
    from urllib.parse import quote_plus
    from . import channels
    from sqlalchemy.orm import selectinload
    from .people import best
    # «Жду ответа» и «Ответил» уже в переписке — искать ЛПРа там незачем
    statuses = [s for s in TASK_STATUSES if s not in ("awaiting", "replied")]
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.tier.in_(["A", "B"]),
                                            Company.status.in_(statuses), Company.campaign.is_(None))
                      .options(selectinload(Company.socials), selectinload(Company.contacts),
                               selectinload(Company.signals))
                      .order_by(Company.score.desc().nullslast()).limit(300)).all()
    out = []
    for c in rows:
        if "нет ЛПР" in c.tag_list or channels.has_dm(channels.available(c)):
            continue
        b = c.brief or {}
        brand = b.get("brand_name") or c.name or c.domain
        p = best(c)
        name = p["name"] if p else None
        li_q = f"{name} {brand}" if name else f"{brand} founder"
        g_q = (f'site:linkedin.com/in "{name}" "{brand}"' if name
               else f'site:linkedin.com/in "{brand}" (founder OR CEO OR owner OR CTO)')
        out.append({"c": c, "brand": brand, "person": p,
                    "li": "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(li_q),
                    "google": "https://www.google.com/search?q=" + quote_plus(g_q),
                    "x": "https://x.com/search?f=user&q=" + quote_plus(name or f"{brand} founder")})
        if len(out) >= limit:
            break
    # сначала те, где имя ЛПРа уже известно: найти профиль быстрее
    out.sort(key=lambda r: (r["person"] is None, -(r["c"].score or 0)))
    return out


def awaiting(db: Session) -> list[dict]:
    """Вкладка «Жду ответа»: сначала те, кому пора повторить (7+ дней без ответа), потом свежие."""
    ids = list(db.scalars(select(Company.id).where(Company.status == "awaiting", Company.is_demo.is_(False))))
    items = task_list(db, limit=1000, only_ids=ids) if ids else []
    items.sort(key=lambda t: (not t["followup"], t["last"] or utcnow()))
    return items


def sent_leads(db: Session, tag: str = "", status: str = "") -> list[dict]:
    """Лиды, которым уже что-то отправили (вручную, письмом или в мессенджере)."""
    from .models import ChatMessage, Conversation
    ids = {cid for (cid,) in db.execute(select(Event.company_id).where(Event.kind == "manual_sent")).all() if cid}
    ids |= {cid for (cid,) in db.execute(select(Message.company_id).where(
        Message.status == "sent", Message.is_demo.is_(False))).all()}
    ids |= {cid for (cid,) in db.execute(select(Conversation.company_id).join(ChatMessage).where(
        ChatMessage.direction == "out", ChatMessage.status == "sent")).all()}
    if not ids:
        return []
    items = task_list(db, limit=1000, only_ids=list(ids))
    mail = dict(db.execute(select(Message.company_id, func.max(Message.sent_at)).where(
        Message.company_id.in_(ids), Message.status == "sent").group_by(Message.company_id)).all())
    out = []
    for t in items:
        c = t["c"]
        if tag and tag not in c.tag_list:
            continue
        if status and c.status != status:
            continue
        t["last"] = max([d for d in (t["last"], mail.get(c.id)) if d], default=None)
        t["sent_kinds"] = [ch for ch in t["channels"] if ch.get("sent_at")]
        out.append(t)
    out.sort(key=lambda t: t["last"] or utcnow(), reverse=True)
    return out


def plan_today(db: Session) -> list[Company]:
    """Следующие шаги на сегодня и просроченные."""
    end = utcnow().replace(hour=23, minute=59, second=59)
    return db.scalars(select(Company).where(Company.next_at.isnot(None), Company.next_at <= end,
                                            Company.status.notin_(["won", "lost", "unsubscribed", "archived", "ignored"]))
                      .order_by(Company.next_at)).all()


PIPELINE = [("contacted", "В контакте"), ("awaiting", "Жду ответа"), ("replied", "Ответил"), ("meeting", "Встреча"),
            ("proposal", "КП отправлено"), ("won", "Сделка"), ("nurture", "Не сейчас"), ("lost", "Отказ")]


def pipeline_board(db: Session) -> list[dict]:
    cols = []
    for key, label in PIPELINE:
        rows = db.scalars(select(Company).where(Company.status == key, Company.is_demo.is_(False))
                          .order_by(Company.next_at.is_(None), Company.next_at, Company.updated_at.desc())
                          .limit(200)).all()
        total = sum(float((c.audit or {}).get("deal_value") or 0) for c in rows)
        cols.append({"key": key, "label": label, "rows": rows, "total": total})
    return cols
