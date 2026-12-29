"""Действия с одним лидом."""
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, select

from .. import (campaigns as campaigns_mod, channels as channels_mod, i18n, metrics as metrics_mod, outreach, pipeline, sync, team as
                team_mod, texts as texts_mod)
from ..config import settings
from ..models import Company, Event, REPLY_LABELS, STATUS_LABELS
from ..utils import utcnow
from ..web import auth, back, get_db, render, saved

router = APIRouter()


@router.get("/leads/{cid}", response_class=HTMLResponse, dependencies=[Depends(auth)])
def lead(request: Request, cid: int, db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        return back(request, "/leads", "Компания не найдена")
    events = db.scalars(select(Event).where(Event.company_id == cid).order_by(Event.created_at.desc())).all()
    task = (metrics_mod.task_list(db, only_ids=[cid]) or [None])[0]
    from .. import campaigns
    camp = campaigns.get(c.campaign)
    from ..models import ThreadMessage
    thread = db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == cid, ThreadMessage.status != "draft")
                        .order_by(ThreadMessage.created_at.desc(), ThreadMessage.id.desc())).all()
    repeat = campaigns.repeat_due(db, Company.id == cid).get(cid)
    return render(request, db, "lead.html", thread=thread, repeat=repeat, c=c, events=events, task=task, camp=camp,
                  card=campaigns.card(c) if camp else None,
                  audit_url=f"{settings.public_base_url}/a/{c.audit_token}")


@router.post("/leads/add", dependencies=[Depends(auth)])
def lead_add(request: Request, domain: str = Form(...), country: str = Form(""), db: Session = Depends(get_db)):
    from ..collectors.common import upsert_company
    from ..utils import domain_from_url
    d = domain_from_url(domain.strip())
    if not d:
        return back(request, "/leads", "Некорректный домен")
    c = upsert_company(db, d, None, country.upper()[:2] or None, "manual")
    if c is None:
        return back(request, "/leads", "Домен в стоп-листе")
    db.commit()
    return back(request, f"/leads/{c.id}", "Компания добавлена — нажмите «Обработать»")


def _drop_status_sent(db: Session, cid: int) -> None:
    """«Отправлено» только статусом, без галочки у контакта, считаем одним сообщением. Появилась галочка — считаем её."""
    for e in db.scalars(select(Event).where(Event.company_id == cid, Event.kind == "manual_sent")):
        if (e.meta or {}).get("via") == "status":
            db.delete(e)


@router.post("/leads/{cid}/status", dependencies=[Depends(auth)])
def lead_status(request: Request, cid: int, status: str = Form(...), next: str = Form(""),
                db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    allowed = STATUS_LABELS if request.state.user.role == "superadmin" else team_mod.MANAGER_STATUSES
    if c and status in allowed and not sync.outdated(db, cid):
        campaigns_mod.set_status(db, c, status)
        if status == "awaiting" and not db.scalar(select(func.count()).select_from(Event).where(
                Event.company_id == cid, Event.kind == "manual_sent")):
            db.add(Event(company_id=cid, kind="manual_sent", meta={"channel": "all", "via": "status"}))
        elif status in campaigns_mod.NOT_STARTED:
            _drop_status_sent(db, cid)
        if status in ("meeting", "won", "lost"):
            db.add(Event(company_id=cid, kind=status))
        if status in ("won", "lost", "meeting"):
            for m in c.messages:
                if m.status in ("draft", "approved"):
                    m.status = "cancelled"
        db.commit()
    return saved(request, bool(c) and status in allowed) or back(request, next if next.startswith("/") else f"/leads/{cid}",
                f"{c.name if c else ''}: статус «{STATUS_LABELS.get(status, status)}»")


@router.post("/leads/{cid}/sent", dependencies=[Depends(auth)])
def lead_sent(request: Request, cid: int, channel: str = Form("linkedin"), next: str = Form("/"),
              db: Session = Depends(get_db)):
    """Отметка «сообщение отправлено вручную»: статус «В контакте» и событие для аналитики."""
    c = db.get(Company, cid)
    if c:
        c.status = "contacted"
        db.add(Event(company_id=cid, kind="manual_sent", meta={"channel": channel}))
        db.commit()
    labels = {"linkedin": "LinkedIn", "email": "email", "form": "форма на сайте", "instagram": "Instagram",
              "facebook": "Facebook", "whatsapp": "WhatsApp", "telegram": "Telegram"}
    return back(request, next if next.startswith("/") else "/",
                f"{c.name if c else ''}: отмечено — отправлено ({labels.get(channel, channel)})")


def _thread_history(db: Session, cid: int, channel: str) -> list[dict]:
    from ..models import ThreadMessage
    rows = db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == cid, ThreadMessage.channel == channel,
                                                  ThreadMessage.status != "draft")
                      .order_by(ThreadMessage.created_at, ThreadMessage.id)).all()
    return [{"direction": m.direction, "text": m.text} for m in rows]


def _draft_next(db: Session, c: Company, channel: str) -> dict:
    from .. import ai
    from ..models import ThreadMessage
    for d in db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == c.id, ThreadMessage.channel == channel,
                                                    ThreadMessage.status == "draft")).all():
        db.delete(d)
    data = ai.next_message(c, channel, _thread_history(db, c.id, channel))
    if data.get("message"):
        db.add(ThreadMessage(company_id=c.id, channel=channel, direction="out", text=data["message"], status="draft",
                             meta={k: data.get(k) for k in ("intent", "stage", "note_ru")}))
    return data


@router.post("/leads/{cid}/reply", dependencies=[Depends(auth)])
def lead_reply(request: Request, cid: int, channel: str = Form(...), text: str = Form(...), next: str = Form(""),
               db: Session = Depends(get_db)):
    """Ответ клиента, вставленный вручную: сохраняем в переписку и пишем наш следующий ответ (ближе к продаже)."""
    from ..models import ThreadMessage
    c = db.get(Company, cid)
    text = text.strip()
    if not c or not text:
        return back(request, next or f"/leads/{cid}", "Пустой ответ")
    has_out = db.scalar(select(func.count()).select_from(ThreadMessage).where(
        ThreadMessage.company_id == cid, ThreadMessage.channel == channel, ThreadMessage.direction == "out",
        ThreadMessage.status == "sent"))
    if not has_out:  # первое наше сообщение — крючок, который ушёл вручную
        b = c.brief or {}
        hook = (b.get("msgs") or {}).get(channel) or (b.get("linkedin_note") if channel == "linkedin" else None)
        sent_at = metrics_mod.channel_touches(db, [cid]).get(cid, {}).get(channel) or utcnow()
        if hook:
            db.add(ThreadMessage(company_id=cid, channel=channel, direction="out", text=hook, status="sent",
                                 created_at=sent_at, sent_at=sent_at))
    db.add(ThreadMessage(company_id=cid, channel=channel, direction="in", text=text[:5000], status="received"))
    db.add(Event(company_id=cid, kind="manual_reply", meta={"channel": channel}))
    db.flush()
    data = _draft_next(db, c, channel)
    intent = data.get("intent")
    if intent == "stop":
        c.status = "lost"
    elif c.status in ("new", "enriched", "queued", "linkedin_task", "manual_review", "contacted", "awaiting"):
        c.status = "replied"
    c.engaged_at = utcnow()
    db.commit()
    tail = {"positive": "интерес", "neutral": "нейтрально", "negative": "отказ", "stop": "просит не писать"}
    return back(request, next or f"/leads/{cid}",
                f"{c.name}: ответ сохранён ({tail.get(intent, intent or '—')}). Следующее сообщение готово — проверьте и отправьте")


@router.post("/leads/{cid}/thread/{mid}/sent", dependencies=[Depends(auth)])
def thread_sent(request: Request, cid: int, mid: int, text: str = Form(""), next: str = Form(""),
                db: Session = Depends(get_db)):
    from ..models import ThreadMessage
    m = db.get(ThreadMessage, mid)
    if m and m.company_id == cid:
        if text.strip():
            m.text = text.strip()[:5000]
        m.status, m.sent_at, m.created_at = "sent", utcnow(), utcnow()
        db.add(Event(company_id=cid, kind="manual_sent", meta={"channel": m.channel, "thread": True}))
        db.commit()
    return back(request, next or f"/leads/{cid}", "Отмечено: ответ отправлен. Когда клиент ответит — вставьте его ответ")


@router.post("/leads/{cid}/thread/{mid}/regen", dependencies=[Depends(auth)])
def thread_regen(request: Request, cid: int, mid: int, next: str = Form(""), db: Session = Depends(get_db)):
    from ..models import ThreadMessage
    m = db.get(ThreadMessage, mid)
    c = db.get(Company, cid)
    if m and c and m.company_id == cid:
        _draft_next(db, c, m.channel)
        db.commit()
    return back(request, next or f"/leads/{cid}", "Сообщение написано заново")


@router.post("/leads/{cid}/thread/{mid}/delete", dependencies=[Depends(auth)])
def thread_delete(request: Request, cid: int, mid: int, next: str = Form(""), db: Session = Depends(get_db)):
    from ..models import ThreadMessage
    m = db.get(ThreadMessage, mid)
    if m and m.company_id == cid:
        db.delete(m)
        db.commit()
    return back(request, next or f"/leads/{cid}", "Сообщение удалено из переписки")


@router.get("/leads/{cid}/shot.jpg", dependencies=[Depends(auth)])
def lead_shot(cid: int, db: Session = Depends(get_db)):
    import base64
    from fastapi.responses import Response
    from ..models import Shot
    s = db.get(Shot, cid)
    if s and s.url:
        return RedirectResponse(s.url)
    if not s or not s.data:
        return Response(status_code=404)
    from ..shots import media_type
    return Response(base64.b64decode(s.data), media_type=media_type(s.data),
                    headers={"Cache-Control": "private, max-age=86400"})


@router.post("/leads/{cid}/regen", dependencies=[Depends(auth)])
def lead_regen(request: Request, cid: int, channel: str = Form(""), next: str = Form(""),
               db: Session = Depends(get_db)):
    """Написать заново сообщение для одного канала (или для всех, если канал не указан)."""
    c = db.get(Company, cid)
    if c:
        brief = pipeline.with_channel_messages(c, dict(c.brief or {}), only=[channel] if channel else None)
        c.brief = brief
        db.commit()
    return back(request, next or f"/leads/{cid}", "Сообщение написано заново")
X_SERVICE_PATHS = {"i", "search", "home", "intent", "share", "hashtag", "explore", "messages", "notifications"}


def _name_from_slug(url: str) -> str:
    """linkedin.com/in/john-smith-4a1b2c → «John Smith» (если имя ЛПРа не ввели)."""
    import re as _re
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    words = [w for w in _re.split(r"[-_.]+", slug) if w.isalpha() and len(w) >= 2]
    return " ".join(w.capitalize() for w in words[:3])


def _parse_dm_link(raw: str) -> tuple[str, str] | None:
    """Ссылка на профиль ЛПРа → (канал, нормальная ссылка или номер)."""
    import re as _re
    from urllib.parse import urlparse
    u = (raw or "").strip()
    if _re.fullmatch(r"\+?[\d\s().-]{8,20}", u):
        return "whatsapp", "+" + _re.sub(r"\D", "", u)
    if not u.startswith("http"):
        u = "https://" + u
    pu = urlparse(u)
    host, parts = (pu.hostname or "").lower(), [x for x in pu.path.split("/") if x]
    bare = host.removeprefix("www.").removeprefix("mobile.")
    if (bare == "linkedin.com" or bare.endswith(".linkedin.com")) and len(parts) >= 2 and parts[0] == "in":
        return "linkedin", f"https://www.linkedin.com/in/{parts[1]}"
    if bare in ("x.com", "twitter.com") and parts and parts[0].lower() not in X_SERVICE_PATHS:
        return "x", f"https://x.com/{parts[0].lstrip('@')}"
    if host in ("t.me", "telegram.me") and parts:
        return "telegram", "@" + parts[0]
    if host == "wa.me" and parts:
        return "whatsapp", "+" + _re.sub(r"\D", "", parts[0])
    if "whatsapp.com" in host:
        m = _re.search(r"phone=\+?(\d{8,15})", pu.query)
        if m:
            return "whatsapp", "+" + m.group(1)
    return None


@router.post("/leads/{cid}/dm-link", dependencies=[Depends(auth)])
def lead_dm_link(request: Request, cid: int, url: str = Form(...), name: str = Form(""), title: str = Form(""),
                 next: str = Form(""), db: Session = Depends(get_db)):
    """Вы нашли ЛПРа сами (LinkedIn, X, Telegram, WhatsApp): сохраняем контакт, пишем сообщения — лид в задачах."""
    from ..collectors.local_business import add_social
    from ..people import best
    c = db.get(Company, cid)
    parsed = _parse_dm_link(url)
    if not c or not parsed:
        return back(request, next or f"/leads/{cid}", "Не понял ссылку: нужна ссылка на профиль LinkedIn (linkedin.com/in/…), X, Telegram или номер WhatsApp")
    kind, value = parsed
    p = best(c)
    person = (name.strip() or (p["name"] if p else "")
              or (_name_from_slug(value) if kind == "linkedin" else "") or "Основатель")
    audit = dict(c.audit or {})
    if kind in ("linkedin", "x"):
        ppl = [x for x in (audit.get("people") or []) if x.get("name", "").lower() != person.lower()]
        prev = {}
        for x in audit.get("people") or []:
            if x.get("name", "").lower() == person.lower():
                prev = x
                break
        ppl.insert(0, {**prev, "name": person, "title": title.strip() or prev.get("title") or (p or {}).get("title"),
                       "source": "вручную", ("linkedin" if kind == "linkedin" else "twitter"): value})
        audit["people"] = ppl
    else:
        add_social(db, c, kind, value, None, "вручную")
        audit["dm_manual"] = sorted(set(audit.get("dm_manual") or []) | {kind})
    c.audit = audit
    if not (c.brief or {}).get("owner_name") and person != "Основатель":
        c.brief = {**(c.brief or {}), "owner_name": person, "owner_title": title.strip() or None}
    db.commit()
    db.refresh(c)
    try:
        c.brief = pipeline.with_channel_messages(c, dict(c.brief or {}))
        db.commit()
    except Exception:
        db.rollback()
    return back(request, next or f"/leads/{cid}", f"{c.name}: контакт ЛПРа сохранён, лид в задачах на дашборде")


@router.post("/leads/{cid}/check", dependencies=[Depends(auth)])
def lead_check(request: Request, cid: int, key: str = Form(...), value: str = Form(""), next: str = Form("/"),
               db: Session = Depends(get_db)):
    """Ручная проверка лида кампании: реклама, соцсети, контакт ЛПРа. Сила пересчитывается сразу."""
    from .. import campaigns
    c = db.get(Company, cid)
    if not c or not campaigns.get(c.campaign):
        return back(request, "/", "Лид не найден")
    if key in campaigns.CHECKS and value in ("yes", "no", ""):
        val = {"yes": True, "no": False}.get(value)
    elif key == "size" and value in ("ok", "small", "big"):
        audit = dict(c.audit or {})
        audit["camp"] = {**(audit.get("camp") or {}), "size": {"ok": "20–400", "small": "меньше 20", "big": "больше 400"}[value],
                         "size_mid": {"ok": 150, "small": 10, "big": 1000}[value]}
        c.audit = audit
        if value != "ok":
            from ..collectors.tr_logistics import reject
            reject(c, f"Размер вне 20–400: {audit['camp']['size']} чел.")
        db.commit()
        return back(request, "/", f"{c.name}: " + ("размер подходит, лид в очереди" if value == "ok" else "отсеяли по размеру"))
    elif key == "contact" and (value in campaigns.CONTACT_POINTS or not value):
        val = value or None
    else:
        return back(request, "/")
    audit = dict(c.audit or {})
    camp = dict(audit.get("camp") or {})
    checks = dict(camp.get("checks") or {})
    checks.pop(key, None)
    if val is not None:
        checks[key] = val
    camp["checks"] = checks
    audit["camp"] = camp
    c.audit = audit
    campaigns.apply(c)
    db.commit()
    return back(request, next if next.startswith("/") and not next.startswith("//") else "/",
                f"{c.name}: сохранено, сила {c.score:.0f}")


def _camp_update(c: Company, **fields) -> None:
    c.audit = {**(c.audit or {}), "camp": {**campaigns_mod.data(c), **fields}}


@router.post("/leads/{cid}/contact-sent", dependencies=[Depends(auth)])
def contact_sent(request: Request, cid: int, contact: str = Form(...), on: str = Form("1"), next: str = Form("/"),
                 text: str = Form(""), db: Session = Depends(get_db)):
    """Галочка «Отправлено» у контакта. Статус лида человек меняет сам."""
    from ..models import ThreadMessage
    db.execute(select(Company.id).where(Company.id == cid).with_for_update())   # две галочки сразу не затрут друг друга
    c = db.get(Company, cid)
    row = next_url = None
    if c and campaigns_mod.get(c.campaign):
        row = {x["id"]: x for x in campaigns_mod.contacts(c)}.get(contact)
    next_url = next if next.startswith("/") and not next.startswith("//") else "/"
    if not row:
        return saved(request, False) or back(request, next_url, "Контакт не найден")
    sent = dict(campaigns_mod.data(c).get("sent") or {})
    last = db.scalar(select(Event).where(Event.company_id == cid, Event.kind == "awaiting").order_by(Event.id.desc()).limit(1))
    if on == "1":
        sent[contact] = utcnow().isoformat(timespec="seconds")
        _drop_status_sent(db, cid)
        kind = row["kind"] if row["kind"] in channels_mod.CHANNELS else "all"
        db.add(Event(company_id=cid, kind="manual_sent", meta={"channel": kind, "contact": contact}))
        if text.strip():                          # что именно отправили — сразу в переписку лида
            db.add(ThreadMessage(company_id=cid, channel=row["kind"], direction="out", text=text.strip()[:5000],
                                 status="sent", sent_at=utcnow(), meta={"contact": contact}))
        due = last is None or last.created_at <= utcnow() - timedelta(days=campaigns_mod.REPEAT_DAYS)
        if c.status == "awaiting" and due:        # повторное сообщение после 7 дней тишины
            db.add(Event(company_id=cid, kind="awaiting"))
    else:
        sent.pop(contact, None)
        for e in db.scalars(select(Event).where(Event.company_id == cid, Event.kind == "manual_sent")
                            .order_by(Event.id.desc())):
            if (e.meta or {}).get("contact") == contact:
                db.delete(e)
                break
        for m in db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == cid, ThreadMessage.direction == "out")
                            .order_by(ThreadMessage.id.desc())):
            if (m.meta or {}).get("contact") == contact:
                db.delete(m)
                break
    _camp_update(c, sent=sent)
    db.commit()
    return saved(request) or back(request, next_url, f"{c.name}: " + ("отметка снята" if on != "1" else "отмечено"))


@router.post("/leads/{cid}/contact-add", dependencies=[Depends(auth)])
def contact_add(request: Request, cid: int, value: str = Form(...), name: str = Form(""), next: str = Form("/"),
                db: Session = Depends(get_db)):
    """Вы нашли ЛПРа сами: сохраняем ссылку, номер или личную почту. Контакт даёт лиду 15 баллов."""
    import re as _re
    c = db.get(Company, cid)
    next_url = next if next.startswith("/") and not next.startswith("//") else "/"
    if not c or not campaigns_mod.get(c.campaign):
        return back(request, "/", "Лид не найден")
    v = value.strip()
    parsed = ("email", v.lower()) if _re.fullmatch(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", v) else _parse_dm_link(v)
    if not parsed:
        return back(request, next_url, "Не понял контакт: нужна ссылка linkedin.com/in/…, X или Telegram, номер WhatsApp или почта")
    kind, val = parsed
    d = campaigns_mod.data(c)
    rows = [x for x in d.get("contacts") or [] if (x["kind"], x["value"]) != (kind, val)]
    rows.append({"kind": kind, "value": val, "level": "lpr", "source": "вручную",
                 "name": name.strip()[:80] or (d.get("head") or {}).get("name"), "role": (d.get("head") or {}).get("role")})
    _camp_update(c, contacts=rows, checks={**(d.get("checks") or {}), "contact": "personal"})
    campaigns_mod.apply(c)
    db.commit()
    return back(request, next_url, f"{c.name}: контакт сохранён, сила {c.score:.0f}")


@router.post("/leads/{cid}/texts", dependencies=[Depends(auth)])
def lead_texts(request: Request, cid: int, next: str = Form("/"), db: Session = Depends(get_db)):
    """Новые варианты сообщений через AI, с учётом сигналов и описания компании."""
    c = db.get(Company, cid)
    next_url = next if next.startswith("/") and not next.startswith("//") else "/"
    if not c or not campaigns_mod.get(c.campaign):
        return back(request, "/", "Лид не найден")
    try:
        new = texts_mod.generate(c)
    except Exception as exc:
        credit = "credit balance" in str(exc).lower()
        return back(request, next_url, "Новые тексты не написаны: на счёте Anthropic API нет денег. Готовые варианты остались"
                    if credit else "Новые тексты не написаны, попробуйте ещё раз. Готовые варианты остались")
    _camp_update(c, texts=(new + (campaigns_mod.data(c).get("texts") or []))[:9])
    db.commit()
    return back(request, next_url, f"{c.name}: новых вариантов {len(new)}")


@router.post("/leads/{cid}/log", dependencies=[Depends(auth)])
def lead_log(request: Request, cid: int, text: str = Form(...), direction: str = Form("in"), channel: str = Form("linkedin"),
             next: str = Form(""), db: Session = Depends(get_db)):
    """Запись переписки или итога звонка вручную: что написали мы и что ответил клиент. AI не вызывается."""
    from ..models import ThreadMessage
    c = db.get(Company, cid)
    if not c or not text.strip() or direction not in ("in", "out") or channel not in campaigns_mod.CONTACT_KINDS:
        return back(request, next or f"/leads/{cid}", "Не записано: проверьте текст и канал")
    db.add(ThreadMessage(company_id=cid, channel=channel, direction=direction, text=text.strip()[:5000],
                         status="received" if direction == "in" else "sent", sent_at=utcnow()))
    db.add(Event(company_id=cid, kind="manual_reply" if direction == "in" else "manual_sent", meta={"channel": channel}))
    if direction == "in" and c.status in ("new", "enriched", "queued", "linkedin_task", "manual_review", "contacted",
                                          "awaiting", "nurture", "ignored"):
        c.status = "replied"
        c.engaged_at = utcnow()
    elif direction == "out" and c.status in campaigns_mod.TODO:
        c.status = "awaiting"
        db.add(Event(company_id=cid, kind="awaiting"))
    db.commit()
    return back(request, next or f"/leads/{cid}", "Записано в переписку")


@router.post("/leads/{cid}/no-dm", dependencies=[Depends(auth)])
def lead_no_dm(request: Request, cid: int, next: str = Form(""), db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if c and "нет ЛПР" not in c.tag_list:
        c.tags = ", ".join(c.tag_list + ["нет ЛПР"])
        db.commit()
    return back(request, next or "/", f"{c.name if c else ''}: помечено «нет ЛПР», из списка поиска убрано")


@router.post("/leads/{cid}/awaiting", dependencies=[Depends(auth)])
def lead_awaiting(request: Request, cid: int, next: str = Form("/"), db: Session = Depends(get_db)):
    """«Отправил сообщения»: лид уходит из задач в статус «Жду ответа». Через 7 дней без ответа
    он вернётся в задачи с повторным касанием."""
    c = db.get(Company, cid)
    if c:
        touched = db.scalar(select(func.count()).select_from(Event).where(
            Event.company_id == cid, Event.kind == "manual_sent"))
        if not touched:  # ни один канал не отмечен — считаем, что написали, чтобы пошёл отсчёт до повтора
            db.add(Event(company_id=cid, kind="manual_sent", meta={"channel": "all"}))
        c.status = "awaiting"
        db.add(Event(company_id=cid, kind="awaiting"))
        db.commit()
    return back(request, next if next.startswith("/") else f"/leads/{cid}",
                f"{c.name if c else ''}: отмечено")


@router.post("/leads/{cid}/next", dependencies=[Depends(auth)])
def lead_next(request: Request, cid: int, next_step: str = Form(""), next_at: str = Form(""), next: str = Form(""),
              db: Session = Depends(get_db)):
    from datetime import datetime
    c = db.get(Company, cid)
    if c:
        c.next_step = next_step.strip()[:300] or None
        try:
            c.next_at = datetime.fromisoformat(next_at) if next_at else None
        except ValueError:
            c.next_at = None
        db.commit()
    return back(request, next if next.startswith("/") else f"/leads/{cid}", "Следующий шаг сохранён")


@router.post("/leads/{cid}/deal", dependencies=[Depends(auth)])
def lead_deal(request: Request, cid: int, value: str = Form(""), next: str = Form(""), db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if c:
        try:
            v = float(value.replace(" ", "").replace(",", ".")) if value.strip() else None
        except ValueError:
            v = None
        c.audit = {**(c.audit or {}), "deal_value": v}
        db.commit()
    return back(request, next if next.startswith("/") else f"/leads/{cid}", "Сумма сделки сохранена")


@router.post("/leads/{cid}/followup", dependencies=[Depends(auth)])
def lead_followup(request: Request, cid: int, next: str = Form("/"), db: Session = Depends(get_db)):
    """Тексты для повторного касания во всех каналах."""
    from .. import ai
    c = db.get(Company, cid)
    if c:
        kinds = [ch["kind"] for ch in channels_mod.available(c) if ch["kind"] != "form"]
        brief = dict(c.brief or {})
        brief["msgs_fu"] = ai.channel_followups(c, brief, kinds, brief.get("msgs") or {})
        c.brief = brief
        db.commit()
    return back(request, next if next.startswith("/") else "/", "Тексты для повторного касания готовы")


@router.post("/api/status/{cid}", dependencies=[Depends(auth)])
def api_status(cid: int, status: str = Form(...), db: Session = Depends(get_db)):
    """Смена статуса перетаскиванием на доске (без перезагрузки страницы)."""
    c = db.get(Company, cid)
    if not c or status not in STATUS_LABELS:
        return JSONResponse({"ok": False}, status_code=400)
    campaigns_mod.set_status(db, c, status)
    if status in ("meeting", "won", "lost"):
        db.add(Event(company_id=cid, kind=status))
        for m in c.messages:
            if m.status in ("draft", "approved"):
                m.status = "cancelled"
    db.commit()
    return JSONResponse({"ok": True})


@router.post("/leads/{cid}/notfound", dependencies=[Depends(auth)])
def lead_not_found(request: Request, cid: int, channel: str = Form(...), undo: str = Form(""),
                   next: str = Form("/"), db: Session = Depends(get_db)):
    """«Контакт не найден» в канале (нет ЛПР в LinkedIn, номер не в WhatsApp, адрес не работает). Лид не прячется."""
    c = db.get(Company, cid)
    if c is None:
        return back(request, "/")
    label = channels_mod.CHANNELS.get(channel, {}).get("label", channel)
    if undo:
        for e in db.scalars(select(Event).where(Event.company_id == cid, Event.kind == "contact_not_found")).all():
            if (e.meta or {}).get("channel") == channel:
                db.delete(e)
        if "нет контакта" in c.tag_list:
            c.tags = ", ".join(t for t in c.tag_list if t != "нет контакта") or None
        db.commit()
        return back(request, next if next.startswith("/") else "/", f"{c.name}: {label} — снова в работе")
    db.add(Event(company_id=cid, kind="contact_not_found", meta={"channel": channel}))
    db.commit()
    task = (metrics_mod.task_list(db, only_ids=[cid]) or [None])[0]
    if task and task["all_not_found"] and "нет контакта" not in c.tag_list:
        c.tags = ", ".join(c.tag_list + ["нет контакта"])
        db.commit()
    return back(request, next if next.startswith("/") else "/", f"{c.name}: {label} — контакт не найден")


@router.post("/leads/{cid}/note", dependencies=[Depends(auth)])
def lead_note(request: Request, cid: int, next: str = Form("/"), db: Session = Depends(get_db)):
    """Подготовить заметку для LinkedIn (если AI ещё не сделал её при обработке)."""
    c = db.get(Company, cid)
    if c:
        c.brief = pipeline.with_channel_messages(c, dict(c.brief or {}))
        db.commit()
    return back(request, next if next.startswith("/") else "/", "Сообщения для всех каналов готовы")


@router.post("/leads/{cid}/tags", dependencies=[Depends(auth)])
def lead_tags(request: Request, cid: int, tags: str = Form(""), add: str = Form(""), next: str = Form(""),
              db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if c:
        items = [i18n.untag(request, t.strip()) for t in (tags.split(",") if not add else c.tag_list + [add]) if t.strip()]
        c.tags = ", ".join(dict.fromkeys(items))[:500] or None
        db.commit()
    return back(request, next if next.startswith("/") else f"/leads/{cid}", "Теги сохранены")


@router.post("/leads/import", dependencies=[Depends(auth)])
async def leads_import(request: Request, db: Session = Depends(get_db)):
    """Загрузка файла с лидами (JSON) из админки. Лиды, которые уже есть, не меняет."""
    import json as jsonlib
    from .. import scoring
    from ..transfer import import_companies
    form = await request.form()
    try:
        items = jsonlib.loads((await form["file"].read()).decode("utf-8-sig"))
        assert isinstance(items, list) and all(isinstance(i, dict) for i in items)
    except Exception:
        return back(request, "/leads", "Не получилось прочитать файл: нужен файл .json с лидами")
    st = import_companies(db, items)
    db.commit()
    for c in db.scalars(select(Company).where(Company.domain.in_([(i.get("domain") or "").lower() for i in items]),
                                              Company.campaign.isnot(None))):
        db.refresh(c, ["signals"])
        scoring.apply(c)
    db.commit()
    return back(request, "/", f"Загружено лидов: {st['created'] + st['updated']}, пропущено: {st['skipped']}")


@router.post("/leads/{cid}/process", dependencies=[Depends(auth)])
def lead_process(request: Request, cid: int, db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        return back(request, "/leads")
    if c.status not in ("new", "enriched"):
        c.status = "enriched" if c.page_text else "new"
        for m in c.messages:
            if m.status == "draft":
                m.status = "cancelled"
    db.commit()
    try:
        pipeline.process_company(db, c)
        msg = "Компания обработана"
    except Exception as exc:
        db.rollback()
        msg = f"Ошибка: {exc}"
    return back(request, f"/leads/{cid}", msg)


@router.post("/leads/{cid}/reply", dependencies=[Depends(auth)])
def lead_reply(request: Request, cid: int, from_email: str = Form(""), text: str = Form(...),
               db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        return back(request, "/leads")
    sender = from_email.strip().lower() or (c.contacts[0].email if c.contacts else f"unknown@{c.domain}")
    last = next((m for m in sorted(c.messages, key=lambda m: m.sent_at or utcnow(), reverse=True)
                 if m.status == "sent"), None)
    r = outreach.apply_reply(db, c, sender, text, last)
    return back(request, f"/leads/{cid}", f"Ответ добавлен: {REPLY_LABELS.get(r.category, r.category)}")


@router.post("/leads/{cid}/domain", dependencies=[Depends(auth)])
def lead_domain(request: Request, cid: int, domain: str = Form(...), db: Session = Depends(get_db)):
    from ..utils import domain_from_url
    c = db.get(Company, cid)
    d = domain_from_url(domain.strip())
    if not c or not d:
        return back(request, f"/leads/{cid}", "Некорректный домен")
    other = db.scalar(select(Company).where(Company.domain == d).execution_options(include_archived=True))
    if other:
        other.archived_at = None
    if other and other.id != c.id:
        for s in list(c.signals):  # переносим сигналы в существующую компанию
            s.company = other
        for n in list(c.notes):    # заметки не удаляются никогда
            n.company = other
        db.flush()
        db.expire(c, ["notes"])
        db.delete(c)
        db.commit()
        return back(request, f"/leads/{other.id}", "Компания с таким доменом уже была — сигналы перенесены")
    c.domain, c.status = d, "new"
    db.commit()
    return back(request, f"/leads/{cid}", "Домен сохранён — нажмите «Обработать заново»")
