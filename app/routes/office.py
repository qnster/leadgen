"""Старые разделы: письма, мессенджеры, тендеры, запуски, настройки."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, select

from .. import compliance, metrics as metrics_mod, outreach, pipeline
from ..config import settings
from ..db import SessionLocal
from ..jobs import _load_sender
from ..models import ChatMessage, CONV_STATUS, Conversation, Event, Message, RunLog, SIGNAL_LABELS, Suppression, Tender, TENDER_STATUS
from ..utils import utcnow
from ..web import auth, back, get_db, render

router = APIRouter()


@router.get("/deliverability", response_class=HTMLResponse, dependencies=[Depends(auth)])
def deliverability_page(request: Request, domain: str = "", db: Session = Depends(get_db)):
    from ..deliverability import check_domain
    domains = [domain.strip().lower()] if domain.strip() else sorted({b["email"].split("@")[1]
                                                                      for b in settings.mailboxes if "@" in b.get("email", "")})
    return render(request, db, "deliverability.html", results=[check_domain(d) for d in domains if d], domain=domain)


@router.get("/review", response_class=HTMLResponse, dependencies=[Depends(auth)])
def review(request: Request, db: Session = Depends(get_db)):
    from ..scoring import priority_key
    drafts = db.scalars(select(Message).where(Message.status == "draft").order_by(Message.created_at)).all()
    drafts.sort(key=lambda m: (0 if m.kind == "reply" else 1, priority_key(m.company)))
    return render(request, db, "review.html", drafts=drafts, footer=outreach.footer())


@router.post("/messages/{mid}/approve", dependencies=[Depends(auth)])
def approve(request: Request, mid: int, subject: str = Form(...), body: str = Form(...),
            db: Session = Depends(get_db)):
    m = db.get(Message, mid)
    if m:
        m.subject, m.body, m.status, m.due_at = subject.strip(), body.strip(), "approved", utcnow()
        db.commit()
        if m.kind == "reply":  # ответ лиду уходит сразу, не ждёт утреннего окна
            stats = outreach.send_due(db, ignore_hours=True, only_ids=[m.id])
            return back(request, "/review", "Ответ отправлен" if stats.get("sent") else
                        "Ответ одобрен и уйдёт при следующей отправке")
    return back(request, "/review", "Письмо одобрено и встанет в очередь отправки")


@router.post("/messages/{mid}/reject", dependencies=[Depends(auth)])
def reject(request: Request, mid: int, db: Session = Depends(get_db)):
    m = db.get(Message, mid)
    if m:
        m.status = "rejected"
        if m.kind != "reply":
            m.company.status = "manual_review"
        db.commit()
    return back(request, "/review", "Письмо отклонено")


@router.post("/messages/{mid}/regenerate", dependencies=[Depends(auth)])
def regenerate(request: Request, mid: int, db: Session = Depends(get_db)):
    m = db.get(Message, mid)
    if m and m.contact:
        m.status = "cancelled"
        if m.kind == "reply":
            last_in = max(m.company.replies, key=lambda r: r.received_at, default=None)
            last_out = max((x for x in m.company.messages if x.sent_at), key=lambda x: x.sent_at, default=None)
            if last_in:
                outreach.draft_reply_message(db, m.company, last_in, last_out)
        else:
            pipeline.draft_first_email(db, m.company, m.contact)
        db.commit()
    return back(request, "/review", "Создан новый вариант")


@router.get("/replies", response_class=HTMLResponse, dependencies=[Depends(auth)])
def replies(request: Request, db: Session = Depends(get_db)):
    from ..models import Reply
    rows = db.scalars(select(Reply).order_by(Reply.received_at.desc()).limit(300)).all()
    return render(request, db, "replies.html", rows=rows)


@router.get("/suppression", response_class=HTMLResponse, dependencies=[Depends(auth)])
def suppression(request: Request, db: Session = Depends(get_db)):
    rows = db.scalars(select(Suppression).order_by(Suppression.created_at.desc())).all()
    return render(request, db, "suppression.html", rows=rows)


@router.post("/suppression", dependencies=[Depends(auth)])
def suppression_add(request: Request, value: str = Form(...), reason: str = Form(""), db: Session = Depends(get_db)):
    v = value.strip().lower()
    if v and "@" not in v:
        v = "@" + v
    if v and not db.scalar(select(Suppression).where(Suppression.value == v)):
        db.add(Suppression(value=v, reason=reason or "вручную"))
        db.commit()
    return back(request, "/suppression", "Добавлено в стоп-лист")


@router.post("/suppression/{sid}/delete", dependencies=[Depends(auth)])
def suppression_delete(request: Request, sid: int, db: Session = Depends(get_db)):
    s = db.get(Suppression, sid)
    if s:
        db.delete(s)
        db.commit()
    return back(request, "/suppression", "Удалено")


@router.get("/runs", response_class=HTMLResponse, dependencies=[Depends(auth)])
def runs(request: Request, db: Session = Depends(get_db)):
    rows = db.scalars(select(RunLog).order_by(RunLog.started_at.desc()).limit(30)).all()
    return render(request, db, "runs.html", rows=rows, kinds=pipeline.RUN_KINDS, paused=pipeline.is_paused())


@router.post("/runs-pause", dependencies=[Depends(auth)])
def runs_pause(request: Request, paused: str = Form(...)):
    pipeline.set_paused(paused == "1")
    return back(request, "/runs", "Автозапуски на паузе" if paused == "1" else "Автозапуски включены")


@router.post("/runs/{kind}", dependencies=[Depends(auth)])
def run_start(request: Request, kind: str):
    if kind not in pipeline.RUN_KINDS:
        return back(request, "/runs")
    ok = pipeline.run_async(kind)
    return back(request, "/" if kind == "collect_tr" else "/campaigns" if kind.startswith("apify") else "/runs", "Задача запущена" if ok else "Уже выполняется другая задача")


@router.get("/settings", response_class=HTMLResponse, dependencies=[Depends(auth)])
def settings_page(request: Request, db: Session = Depends(get_db)):
    from .. import notify
    from ..messenger import telegram_ready
    return render(request, db, "settings.html", rules=compliance.RULES_TABLE, mailboxes=outreach.mailbox_status(db),
                  notify_bot=notify.bot_ready(db), notify_chat=notify.chat_id(db), tg_account=telegram_ready())


@router.post("/settings/sender", dependencies=[Depends(auth)])
def settings_sender(request: Request, name: str = Form(...), title: str = Form(""), db: Session = Depends(get_db)):
    from ..models import KV
    value = {"name": name.strip(), "title": title.strip()}
    row = db.get(KV, "sender")
    if row is None:
        db.add(KV(key="sender", value=value))
    else:
        row.value = value
    db.commit()
    _load_sender()
    started = pipeline.run_async("rewrite")
    return back(request, "/settings", f"Отправитель: {value['name']}. " + (
        "Готовые тексты переписываются — 5–10 минут, следите в «Запусках»." if started else
        "Сейчас идёт другая задача — запустите «Переписать тексты» в «Запусках» чуть позже."))


@router.post("/settings/notify-connect", dependencies=[Depends(auth)])
def notify_connect(request: Request, db: Session = Depends(get_db)):
    from .. import notify
    if not settings.tg_notify_bot_token:
        return back(request, "/settings", "Сначала добавьте TG_NOTIFY_BOT_TOKEN (см. инструкцию ниже)")
    try:
        chat = notify.discover_chat(db)
    except Exception as exc:
        return back(request, "/settings", f"Telegram не ответил: {exc}")
    if not chat:
        return back(request, "/settings", "Бот пока не получил сообщений: откройте его в Telegram и нажмите Start")
    notify.send(db, "Лидогенератор подключён: сюда будут приходить новости о лидах.")
    return back(request, "/settings", "Уведомления подключены — проверьте Telegram")


@router.post("/settings/notify-test", dependencies=[Depends(auth)])
def notify_test(request: Request, db: Session = Depends(get_db)):
    from .. import notify
    channel = notify.send(db, "Тест уведомлений лидогенератора: всё работает.")
    return back(request, "/settings", {"bot": "Отправлено ботом", "saved": "Отправлено в «Избранное» Telegram",
                                       "none": "Не отправлено: уведомления не настроены"}[channel])


@router.get("/analytics", response_class=HTMLResponse, dependencies=[Depends(auth)])
def analytics_page(request: Request, db: Session = Depends(get_db)):
    from .. import experiments, learning
    data = learning.compute(db)
    return render(request, db, "analytics.html", data=data, experiments=experiments.report(db),
                  angles=experiments.ANGLES, niche_rows=metrics_mod.niche_breakdown(db),
                  speed=metrics_mod.speed_to_lead(db), SIGNAL_LABELS=SIGNAL_LABELS)


@router.get("/tenders", response_class=HTMLResponse, dependencies=[Depends(auth)])
def tenders_page(request: Request, status: str = "", source: str = "", go: str = "", show_closed: int = 0,
                 db: Session = Depends(get_db)):
    stmt = select(Tender)
    if status:
        stmt = stmt.where(Tender.status == status)
    if source:
        stmt = stmt.where(Tender.source == source)
    if not show_closed:
        stmt = stmt.where(or_(Tender.deadline.is_(None), Tender.deadline >= utcnow()))
    rows = db.scalars(stmt.order_by(Tender.fit.desc().nullslast(), Tender.deadline).limit(400)).all()
    if go == "1":
        rows = [t for t in rows if (t.ai or {}).get("go")]
    sources = sorted({s for (s,) in db.execute(select(Tender.source).distinct()).all() if s})
    return render(request, db, "tenders.html", rows=rows, sources=sources, now=utcnow(),
                  f={"status": status, "source": source, "go": go, "show_closed": show_closed})


@router.post("/tenders/{tid}/status", dependencies=[Depends(auth)])
def tender_status(request: Request, tid: int, status: str = Form(...), db: Session = Depends(get_db)):
    t = db.get(Tender, tid)
    if t and status in TENDER_STATUS:
        t.status = status
        db.add(Event(kind=f"tender_{status}", meta={"tender_id": tid}))
        db.commit()
    return back(request, request.headers.get("referer") or "/tenders", "Статус тендера обновлён")


def _manual_queue(db: Session) -> list:
    """Одобренные сообщения, которые отправляет человек (WhatsApp, Instagram, Facebook, Telegram без API)."""
    from .. import messenger
    rows = db.scalars(select(ChatMessage).join(Conversation).where(
        ChatMessage.direction == "out", ChatMessage.status == "approved").order_by(ChatMessage.created_at)).all()
    from ..scoring import priority_key
    rows = [m for m in rows if not m.conversation.company.archived_at and messenger.is_manual(m.conversation)]
    rows.sort(key=lambda m: priority_key(m.conversation.company))
    return rows


@router.get("/messengers", response_class=HTMLResponse, dependencies=[Depends(auth)])
def messengers_page(request: Request, status: str = "", channel: str = "", db: Session = Depends(get_db)):
    from .. import messenger
    greetings = db.scalars(select(ChatMessage).where(ChatMessage.kind == "greeting", ChatMessage.status == "draft")
                           .order_by(ChatMessage.created_at)).all()
    pitches = db.scalars(select(ChatMessage).where(ChatMessage.kind.in_(["pitch", "followup"]),
                                                   ChatMessage.status == "draft").order_by(ChatMessage.created_at)).all()
    from ..scoring import priority_key
    greetings.sort(key=lambda m: priority_key(m.conversation.company))
    pitches.sort(key=lambda m: priority_key(m.conversation.company))
    stmt = select(Conversation).order_by(Conversation.updated_at.desc()).limit(300)
    if status:
        stmt = stmt.where(Conversation.status == status)
    if channel:
        stmt = stmt.where(Conversation.channel == channel)
    convs = db.scalars(stmt).all()
    usage = {ch: (messenger.sent_today(db, ch), messenger.daily_limit(ch)) for ch in messenger.CHANNEL_PRIORITY}
    return render(request, db, "messengers.html", greetings=greetings, pitches=pitches, manual=_manual_queue(db),
                  convs=convs, status=status, channel=channel, dm_link=messenger.dm_link,
                  tg_ready=messenger.telegram_ready(), usage=usage, labels=messenger.CHANNEL_LABELS)


@router.post("/messengers/approve-greetings", dependencies=[Depends(auth)])
async def approve_greetings(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    ids = [int(x) for x in form.getlist("ids")]
    n = 0
    for mid in ids:
        m = db.get(ChatMessage, mid)
        if m and m.status == "draft":
            new_text = (form.get(f"text_{mid}") or "").strip()
            m.text = new_text or m.text
            m.status = "approved"
            m.conversation.status = "greeting_approved"
            n += 1
    db.commit()
    return back(request, "/messengers", f"Одобрено приветствий: {n}")


@router.post("/chat/{mid}/approve", dependencies=[Depends(auth)])
def chat_approve(request: Request, mid: int, text: str = Form(...), db: Session = Depends(get_db)):
    m = db.get(ChatMessage, mid)
    if m:
        m.text, m.status = text.strip(), "approved"
        if m.kind in ("pitch", "followup"):
            m.conversation.status = "pitch_approved"
        db.commit()
    return back(request, request.headers.get("referer") or "/messengers", "Сообщение одобрено")


@router.post("/chat/{mid}/reject", dependencies=[Depends(auth)])
def chat_reject(request: Request, mid: int, db: Session = Depends(get_db)):
    m = db.get(ChatMessage, mid)
    if m:
        m.status = "cancelled"
        if m.kind == "greeting":
            m.conversation.status = "closed"
        db.commit()
    return back(request, request.headers.get("referer") or "/messengers", "Сообщение отклонено")


@router.post("/chat/{mid}/sent", dependencies=[Depends(auth)])
def chat_sent(request: Request, mid: int, db: Session = Depends(get_db)):
    from .. import messenger
    m = db.get(ChatMessage, mid)
    if m and m.status == "approved":
        messenger.mark_sent_manually(db, m)
    return back(request, request.headers.get("referer") or "/messengers", "Отмечено как отправленное")


@router.get("/messengers/{cid}", response_class=HTMLResponse, dependencies=[Depends(auth)])
def conversation_page(request: Request, cid: int, db: Session = Depends(get_db)):
    from .. import messenger
    conv = db.get(Conversation, cid)
    if not conv:
        return back(request, "/messengers", "Диалог не найден")
    return render(request, db, "conversation.html", conv=conv, c=conv.company, dm_link=messenger.dm_link,
                  manual=messenger.is_manual(conv), labels=messenger.CHANNEL_LABELS,
                  proto_url=f"{settings.public_base_url}/p/{conv.prototype_token}",
                  building=cid in _building)


@router.post("/messengers/{cid}/inbound", dependencies=[Depends(auth)])
def conversation_inbound(request: Request, cid: int, text: str = Form(...), db: Session = Depends(get_db)):
    from .. import messenger
    conv = db.get(Conversation, cid)
    if conv:
        messenger.add_inbound(db, conv, text.strip())
    return back(request, f"/messengers/{cid}", "Ответ добавлен — AI подготовил предложение, проверьте его ниже")


@router.post("/messengers/{cid}/repitch", dependencies=[Depends(auth)])
def conversation_repitch(request: Request, cid: int, db: Session = Depends(get_db)):
    from .. import messenger
    conv = db.get(Conversation, cid)
    if conv:
        for m in conv.messages:
            if m.status == "draft" and m.direction == "out":
                m.status = "cancelled"
        db.commit()
        messenger.prepare_pitch(db, conv)
    return back(request, f"/messengers/{cid}", "Предложение пересобрано")


@router.post("/messengers/{cid}/status", dependencies=[Depends(auth)])
def conversation_status(request: Request, cid: int, status: str = Form(...), db: Session = Depends(get_db)):
    conv = db.get(Conversation, cid)
    if conv and status in CONV_STATUS:
        conv.status = status
        if status in ("meeting", "won", "lost"):
            conv.company.status = status
            db.add(Event(company_id=conv.company_id, kind=status, meta={"channel": conv.channel}))
        db.commit()
    return back(request, f"/messengers/{cid}", "Статус обновлён")


_building: set[int] = set()


def _build_proto(cid: int) -> None:
    from .. import messenger
    db = SessionLocal()
    try:
        conv = db.get(Conversation, cid)
        messenger.build_prototype(db, conv)
    except Exception as exc:
        conv = db.get(Conversation, cid)
        conv.analysis = {**(conv.analysis or {}), "prototype_error": str(exc)[:300]}
        db.commit()
    finally:
        _building.discard(cid)
        db.close()


@router.post("/messengers/{cid}/prototype", dependencies=[Depends(auth)])
def conversation_prototype(request: Request, cid: int):
    import threading
    if cid not in _building:
        _building.add(cid)
        threading.Thread(target=_build_proto, args=(cid,), daemon=True).start()
    return back(request, f"/messengers/{cid}", "AI собирает прототип — обычно 1–3 минуты, обновите страницу")


@router.get("/api/usage", dependencies=[Depends(auth)])
def api_usage(db: Session = Depends(get_db)):
    """Сколько места занято: база, таблицы, память сервера. Только числа, без данных о лидах."""
    from sqlalchemy import text
    from ..models import Base
    out = {"rows": {t.name: db.scalar(select(func.count()).select_from(t)) for t in Base.metadata.sorted_tables}}
    if db.get_bind().dialect.name == "postgresql":
        out["db_mb"] = round(db.scalar(text("select pg_database_size(current_database())")) / 1048576, 1)
        out["tables_kb"] = {n: round(b / 1024) for n, b in db.execute(text(
            "select relname, pg_total_relation_size(relid) from pg_statio_user_tables where schemaname = 'public' order by 2 desc limit 12"))}
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            out["memory_mb"] = next(int(x.split()[1]) // 1024 for x in f if x.startswith("VmRSS"))
    except OSError:
        pass
    return out
