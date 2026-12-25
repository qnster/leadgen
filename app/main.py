import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, or_, select, true
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import compliance, metrics as metrics_mod, outreach, pipeline
from .config import BASE_DIR, settings
from .db import SessionLocal, init_db
from .models import (CONV_STATUS, REPLY_LABELS, SIGNAL_LABELS, STATUS_LABELS, TENDER_STATUS, ChatMessage, Company,
                     Contact, Conversation, Event, Message, RunLog, Suppression, Tender)
from .utils import utcnow
CSS_V = str(int(max((BASE_DIR / "app" / "static" / f).stat().st_mtime for f in ("style.css", "notes.js", "notes-queue.js"))))


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _load_sender()
    _close_interrupted_runs()
    with SessionLocal() as db:
        campaigns_mod.rescore(db)
    sched = None
    if settings.enable_scheduler:
        from .scheduler import start
        sched = start()
    _start_turkey_once()
    if settings.public_base_url.startswith("https") and _checks_due():
        pipeline.run_async("check_leads")
    yield
    if sched:
        sched.shutdown(wait=False)


def _start_turkey_once() -> None:
    """Первый поиск по Турции запускается сам на сервере и продолжается после перезапуска. Больше сам не стартует."""
    import os
    from .collectors import tr_logistics
    if not os.getenv("RENDER") or not settings.ai_enabled:
        return
    with SessionLocal() as db:
        st = tr_logistics.state(db)
    if not st["finished"] and st["attempts"] < 8 and st.get("stop") != "no_credit":   # без денег ждём кнопку
        pipeline.run_async("collect_tr")


def _checks_due() -> bool:
    """Есть лиды без свежих проверок, и последний раз запускали не меньше 6 часов назад."""
    from . import checks
    from .models import RunLog
    with SessionLocal() as db:
        last = db.scalar(select(RunLog).where(RunLog.kind == "check_leads").order_by(RunLog.id.desc()).limit(1))
        wait = timedelta(minutes=20) if last is not None and last.status == "error" else timedelta(hours=6)   # прерванное продолжаем
        return (last is None or last.started_at < utcnow() - wait) and bool(checks.pending(db))


def _voice_due() -> bool:
    """Ночь в Турции, есть записи без текста или перевода, и последний раз пробовали не меньше 50 минут назад."""
    from . import speech
    from .models import RunLog
    if not (settings.groq_key and speech.is_night()):
        return False
    with SessionLocal() as db:
        last = db.scalar(select(func.max(RunLog.started_at)).where(RunLog.kind == "night_voice"))
        return (last is None or last < utcnow() - timedelta(minutes=50)) and bool(speech.pending(db))


def _pick_campaign(request: Request) -> str:
    """Выбранная кампания: из адреса, иначе та, что выбрали в прошлый раз (общая для дашборда и лидов)."""
    from . import campaigns
    v = request.query_params.get("campaign")
    if v is None:
        v = request.session.get("campaign", "")
    if v != "none" and not campaigns.get(v):
        v = ""
    request.session["campaign"] = v
    return v


def _close_interrupted_runs() -> None:
    """После перезапуска сервиса задачи из прошлого процесса уже не идут — не держим их «в работе» вечно."""
    from .models import RunLog
    db = SessionLocal()
    try:
        for r in db.scalars(select(RunLog).where(RunLog.status == "running")):
            r.status, r.finished_at = "error", r.finished_at or utcnow()
            r.log = (r.log or "") + f"[{utcnow():%H:%M:%S}] Прервано: сервис перезапустился во время задачи\n"
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _load_sender() -> None:
    from .models import KV
    db = SessionLocal()
    try:
        row = db.get(KV, "sender")
        if row and row.value:
            settings.sender_name = row.value.get("name") or settings.sender_name
            settings.sender_title = row.value.get("title") or settings.sender_title
    finally:
        db.close()


app = FastAPI(title="Leadgen", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=14 * 24 * 3600,
                   https_only=settings.public_base_url.startswith("https"))
app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "app" / "templates")
from . import niches as niches_mod  # noqa: E402
from .scoring import explain as explain_score  # noqa: E402

from . import channels as channels_mod  # noqa: E402
from .models import TAG_SUGGESTIONS  # noqa: E402

templates.env.globals.update(explain_score=explain_score, niche_label=niches_mod.label,
                             NICHES=niches_mod.all_niches, CHANNELS=channels_mod.CHANNELS,
                             channels_of=channels_mod.available, TAG_SUGGESTIONS=TAG_SUGGESTIONS)
from .people import people_of as _people_of  # noqa: E402
from . import campaigns as campaigns_mod  # noqa: E402
from . import paid as paid_mod  # noqa: E402
templates.env.globals.update(voice_of=paid_mod.voice, people_of=_people_of, ALL_CAMPAIGNS=campaigns_mod.all_campaigns,
                             campaign_of=campaigns_mod.get, CAMP_CHECKS=campaigns_mod.CHECKS, CAMP_PARTS=campaigns_mod.PARTS, CAMP_MARKS=campaigns_mod.MARKS,
                             CONTACT_LABELS=campaigns_mod.CONTACT_LABELS, CONTACT_KINDS=campaigns_mod.CONTACT_KINDS)
from . import texts as texts_mod  # noqa: E402
from . import team as team_mod  # noqa: E402
templates.env.globals.update(ROLES=team_mod.ROLES, MANAGER_STATUSES=team_mod.MANAGER_STATUSES,
                             STAGES=campaigns_mod.STAGES, STAGE_ICONS=campaigns_mod.STAGE_ICONS, stage_of=campaigns_mod.stage_of)
templates.env.globals.update(TEXT_KINDS=texts_mod.KINDS)
templates.env.globals.update(MIN_PASSWORD=team_mod.MIN_PASSWORD)
from . import i18n  # noqa: E402
templates.env.globals.update(_=i18n._, hint=i18n.hint, lang_of=i18n.lang_of, LANGS=i18n.LANGS, NOT_STARTED=campaigns_mod.NOT_STARTED)
templates.env.globals.update(STATUS_LABELS=STATUS_LABELS, SIGNAL_LABELS=SIGNAL_LABELS,
                             REPLY_LABELS=REPLY_LABELS, TENDER_STATUS=TENDER_STATUS, CONV_STATUS=CONV_STATUS,
                             settings=settings)


def get_db(request: Request):
    db = SessionLocal()
    request.state.db = db
    try:
        yield db
    finally:
        db.close()


class NeedLogin(Exception):
    pass


@app.exception_handler(NeedLogin)
async def _need_login(request: Request, exc: NeedLogin):
    return RedirectResponse("/login", status_code=303)


class NoAccess(Exception):
    pass


@app.exception_handler(NoAccess)
async def _no_access(request: Request, exc: NoAccess):
    return back(request, "/", "Этот раздел или лид вам недоступен")


def auth(request: Request, db: Session = Depends(get_db)):
    """Кто вошёл и что ему можно. request.state.real — вошедший, request.state.user — от чьего лица показываем."""
    real, user = team_mod.current(db, request.session)
    if not real:
        raise NeedLogin()
    request.state.real, request.state.user = real, user
    db.info["uid"] = real.id                      # действия записываются на вошедшего, даже в режиме просмотра
    if not team_mod.access(db, user, request.method, request.scope["route"].path, request.path_params):
        raise NoAccess()


def render(request: Request, db: Session, name: str, **ctx):
    user = getattr(request.state, "user", None)
    real = getattr(request.state, "real", None)
    admin = bool(user and user.role == "superadmin")
    if user:                                      # счётчики на двух вкладках
        ctx["due"] = campaigns_mod.followups(db)
        ctx["new_n"] = db.scalar(select(func.count(Company.id)).where(
            Company.is_demo.is_(False), Company.status.in_(campaigns_mod.NOT_STARTED)))
    ctx.update(
        me=user, real=real, is_admin=admin, viewing=bool(real and user and real.id != user.id),
        team=team_mod.assignable(db) if admin else [], owner_names=team_mod.names(db),
        path=request.url.path,
        running=pipeline._lock.locked(),
        now_date=utcnow().date(),
        css_v=CSS_V,
        flash=request.session.pop("flash", None),
    )
    return templates.TemplateResponse(request, name, ctx)


def saved(request: Request, ok: bool = True):
    """Ответ для отметок без перезагрузки страницы: лид остаётся на месте, пока её не обновят."""
    return JSONResponse({"ok": ok}, status_code=200 if ok else 400) if request.headers.get("x-ajax") else None


def back(request: Request, url: str, flash: str | None = None):
    if flash:
        request.session["flash"] = i18n.flash(request, flash)
    return RedirectResponse("/" if url.startswith(("//", "/\\")) else url, status_code=303)


# ------------------------------------------------------------------ auth

@app.post("/lang")
def set_lang(request: Request, code: str = Form(...), next: str = Form("/")):
    r = back(request, next if next.startswith("/") else "/")
    if code in i18n.LANGS:
        r.set_cookie(i18n.COOKIE, code, max_age=365 * 86400, samesite="lax", secure=request.url.scheme == "https")
    return r


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login")
def login(request: Request, password: str = Form(...), login: str = Form(""), db: Session = Depends(get_db)):
    """Сотрудник входит с логином, владелец — только с паролем ADMIN_PASSWORD."""
    from .models import User
    login = login.strip().lower()
    key = f"{request.client.host if request.client else ''}|{login}"
    if team_mod.blocked(key):
        return templates.TemplateResponse(request, "login.html", {"login": login, "error":
            "Слишком много попыток. Подождите 15 минут"}, status_code=429)
    if login:
        user = db.scalar(select(User).where(User.login == login, User.active.is_(True)))
        ok = team_mod.check_password(password, user.password_hash if user else None)
    else:
        user = team_mod.OWNER
        ok = secrets.compare_digest(password.encode(), settings.admin_password.encode())
    if ok and user:
        team_mod.sign_in(request.session, user)
        return RedirectResponse("/", status_code=303)
    team_mod.failed(key)
    return templates.TemplateResponse(request, "login.html", {"login": login, "error": "Неверный логин или пароль"},
                                      status_code=401)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True}


def _campaign_counts(db: Session) -> dict:
    """Только количества, без названий компаний."""
    from . import campaigns
    return {g["camp"]["id"]: {"scan": g["scan"], "total": g["total"], "first": len(g["first"]), "second": len(g["second"]),
                              "no_size": len(g["no_size"]), "watch": g["watch"], "rejected": g["rejected"]}
            for g in campaigns.dashboard(db)}


@app.get("/version")
def version(db: Session = Depends(get_db)):
    """Какая версия на сервере и сработал ли архив. Без данных о лидах."""
    import os
    from .db import ARCHIVE_KEY
    from .models import KV
    row = db.get(KV, ARCHIVE_KEY)
    old = db.scalar(select(func.count(Company.id)).where(Company.created_at < datetime.fromisoformat(row.value["at"]))) \
        if row else None
    return {"commit": os.getenv("RENDER_GIT_COMMIT", "")[:7], "archived": bool(row), "old_leads_hidden": old == 0,
            "paused": pipeline.is_paused(), "running": pipeline._lock.locked(), "apify": paid_mod.ready(), "campaigns": _campaign_counts(db)}


_INBOUND_HITS: dict[str, list[float]] = {}


@app.get("/start", response_class=HTMLResponse)
def start_page(request: Request, sent: int = 0):
    return templates.TemplateResponse(request, "start.html", {"sent": sent})


@app.post("/start")
def start_submit(request: Request, name: str = Form(""), email: str = Form(""), website: str = Form(""),
                 message: str = Form(""), company_url: str = Form(""), db: Session = Depends(get_db)):
    """Заявка с публичной страницы: новый горячий лид + уведомление. company_url — ловушка для ботов."""
    import time

    from . import notify
    from .collectors.common import upsert_company
    from .models import LeadNote
    from .utils import domain_from_url
    ip = request.client.host if request.client else "?"
    hits = [t for t in _INBOUND_HITS.get(ip, []) if time.time() - t < 3600]
    if company_url or len(hits) >= 5 or "@" not in email:
        return RedirectResponse("/start?sent=1", status_code=303)
    _INBOUND_HITS[ip] = hits + [time.time()]
    domain = domain_from_url(website) or email.split("@")[1].lower()
    c = upsert_company(db, domain, None, None, "inbound")
    if c is None:
        return RedirectResponse("/start?sent=1", status_code=303)
    if not any(ct.email == email.lower() for ct in c.contacts):
        c.contacts.append(Contact(email=email.lower()[:320], name=name[:255] or None, source_url="заявка с сайта"))
    c.status, c.tier = "replied", "A"
    c.tags = ", ".join(dict.fromkeys(c.tag_list + ["заявка"]))
    db.add(LeadNote(company_id=c.id, text=f"Заявка с формы от {name or email}: {message[:3000]}"))
    db.add(Event(company_id=c.id, kind="inbound", meta={"name": name[:100]}))
    db.commit()
    notify.lead_alert(db, c, "inbound", f"Новая заявка: {name or email} ({domain})\n{message[:300]}", cooldown_hours=0)
    return RedirectResponse("/start?sent=1", status_code=303)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page():
    """Полная политика конфиденциальности — ссылку можно отправить тому, кто попросит."""
    import html as htmllib
    import re
    text = (BASE_DIR / "legal" / "privacy-policy.md").read_text(encoding="utf-8")
    if settings.company_registry_code:
        text = text.replace("[REGISTRY CODE]", settings.company_registry_code)
    else:
        text = re.sub(r"^Registry code: \[REGISTRY CODE\]\\\n", "", text, flags=re.M)
    out, in_list, in_table = [], False, False
    for raw in text.splitlines():
        line = htmllib.escape(raw.rstrip("\\"))
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"^\*(.+)\*$", r"<i>\1</i>", line)
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{line[2:]}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if set("".join(cells)) <= set("-: "):
                continue
            if not in_table:
                out.append("<table>")
                in_table = True
            out.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
            continue
        if in_table:
            out.append("</table>")
            in_table = False
        if line.startswith("## "):
            out.append(f"<h2>{line[3:]}</h2>")
        elif line.strip():
            out.append(f"<p>{line}</p>")
    body = "\n".join(out)
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Privacy Policy — {settings.company_name}</title>
<link rel="stylesheet" href="/static/style.css"></head><body><main style="max-width:760px;margin:0 auto">
<h1>Privacy Policy — {settings.company_name}</h1>{body}</main></body></html>""")


@app.api_route("/u/{token}", methods=["GET", "POST"], response_class=HTMLResponse)
def unsubscribe(token: str, db: Session = Depends(get_db)):
    """Отписка в один клик из заголовка List-Unsubscribe (Gmail/Yahoo/Outlook)."""
    from itsdangerous import BadSignature, URLSafeSerializer
    try:
        email_addr = URLSafeSerializer(settings.secret_key, salt="unsubscribe").loads(token)
    except BadSignature:
        return HTMLResponse("Invalid link", status_code=400)
    if not db.scalar(select(Suppression).where(Suppression.value == email_addr)):
        db.add(Suppression(value=email_addr, reason="Отписка по ссылке"))
    contact = db.scalar(select(Contact).where(Contact.email == email_addr))
    if contact:
        for m in contact.company.messages:
            if m.status in ("draft", "approved"):
                m.status = "cancelled"
        contact.company.status = "unsubscribed"
    db.commit()
    return HTMLResponse("<p style='font-family:sans-serif'>You have been unsubscribed. We won't email you again.</p>")


@app.api_route("/cron/{kind}", methods=["GET", "POST"])
def cron(kind: str, token: str = ""):
    """Внешнее расписание (cron-job.org) будит приложение и запускает задачу в фоне."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    if kind not in pipeline.RUN_KINDS:
        return JSONResponse({"ok": False, "error": "unknown kind"}, status_code=404)
    if _voice_due() and pipeline.run_async("night_voice"):     # бесплатный лимит Groq, пауза его не касается
        return {"ok": True, "started": True, "kind": "night_voice"}
    if _checks_due() and pipeline.run_async("check_leads"):    # бесплатно, поэтому работает и на паузе
        return {"ok": True, "started": True, "kind": "check_leads"}
    if pipeline.is_paused():
        return {"ok": True, "started": False, "paused": True}
    return {"ok": True, "started": pipeline.run_async(kind)}


# ------------------------------------------------------------------ dashboard

@app.get("/", response_class=HTMLResponse, dependencies=[Depends(auth)])
def dashboard(request: Request, db: Session = Depends(get_db)):
    """«Новые»: задачи на сегодня. Лид уходит отсюда, как только ему сменили статус."""
    from . import campaigns
    p = request.query_params
    if p.get("stage") and p["stage"] != "linkedin_task":
        return RedirectResponse(f"/leads?{p}", status_code=303)
    cur, admin = _pick_campaign(request), request.state.user.role == "superadmin"
    f = {"q": p.get("q", ""), "sort": p.get("sort", ""), "stage": "linkedin_task",
         "owner": p.get("owner", "") if admin else "", "wrote": p.get("wrote", ""), "claims": p.get("claims", "")}
    groups, other = campaigns.fresh(db, cur, *_lead_filter(f), sort=f["sort"])
    ctx = {}
    if not admin:
        other = [campaigns.card(c) for c in other]
    if admin:
        ctx = dict(about=campaigns.about(db))
    return render(request, db, "tasks.html", cur=cur, groups=groups, other=other, f=f, sorts=NEW_SORTS,
                  switch=campaigns.switcher(db, Company.status.in_(campaigns.NOT_STARTED)), **ctx)


@app.get("/api/metrics", dependencies=[Depends(auth)])
def api_metrics(days: int = 30, db: Session = Depends(get_db)):
    return JSONResponse(metrics_mod.compute(db, max(1, min(days, 365))))


# ------------------------------------------------------------------ leads

NEW_SORTS = {"": "Сначала сильные", "new": "Сначала добавленные недавно", "name": "По названию"}
LEAD_SORTS = {"recent": "Сначала последние изменения", "score": "Сначала сильные", "status": "По статусу",
              "new": "Сначала добавленные недавно", "name": "По названию"}


def _lead_filter(f: dict) -> list:
    """Общие фильтры вкладок «Новые» и «В работе»."""
    out = []
    if f["q"]:
        out.append(or_(Company.domain.ilike(f"%{f['q']}%"), Company.name.ilike(f"%{f['q']}%")))
    if f["owner"] == "none" or f["owner"].isdigit():
        out.append(Company.owner_id.is_(None) if f["owner"] == "none" else Company.owner_id == int(f["owner"]))
    from .models import LeadNote
    mine = select(LeadNote.company_id).where(LeadNote.hidden_at.is_(None))
    if f.get("wrote"):                                       # писал или диктовал человек
        out.append(Company.id.in_(mine.where(LeadNote.source.is_(None))))
    if f.get("claims"):                                      # жалобы, которые добавила программа
        out.append(Company.id.in_(mine.where(LeadNote.source.isnot(None))))
    return out


@app.get("/leads", response_class=HTMLResponse, dependencies=[Depends(auth)])
def leads(request: Request, country: str = "", signal: str = "", q: str = "",
          sort: str = "", analyzed: str = "", niche: str = "", db: Session = Depends(get_db)):
    statuses = [s for s in request.query_params.getlist("status") if s]
    stmt = select(Company).where(Company.is_demo.is_(False)) if not request.query_params.get("demo") else select(Company)
    manager = request.state.user.role == "manager"
    # «В работе»: всё, кроме новых и архива. Архив виден только при выборе статуса «Архив»
    stage = request.query_params.get("stage", "")
    if stage == "linkedin_task" and manager:
        return RedirectResponse(f"/?{request.query_params}", status_code=303)
    if stage in campaigns_mod.STAGES:
        done = Company.status.in_(campaigns_mod.STAGES[stage][1])
    elif stage == "all" or statuses:
        done = Company.status.notin_(campaigns_mod.NOT_STARTED) if manager else true()
    else:
        done = Company.status.notin_([*campaigns_mod.NOT_STARTED, *campaigns_mod.ARCHIVE])
    stmt = stmt.where(done)
    note_f = {k: request.query_params.get(k, "") for k in ("wrote", "claims")}
    sort = sort or "recent"
    if statuses:
        stmt = stmt.where(Company.status.in_(statuses))
    due_ids = list(campaigns_mod.followups(db))
    if request.query_params.get("due"):
        stmt = stmt.where(Company.id.in_(due_ids))
    if analyzed == "yes":
        stmt = stmt.where(Company.fit.isnot(None))
    elif analyzed == "no":
        stmt = stmt.where(Company.fit.is_(None))
    if country:
        stmt = stmt.where(Company.country == country.upper())
    if signal:
        stmt = stmt.where(Company.primary_signal == signal)
    from . import campaigns
    campaign = _pick_campaign(request)
    in_camp = Company.campaign.is_(None) if campaign == "none" else Company.campaign == campaign if campaign else true()
    stmt = stmt.where(in_camp)
    if niche:
        stmt = stmt.where(Company.niche == niche)
    tag = request.query_params.get("tag", "")
    owner = request.query_params.get("owner", "")
    if tag:
        stmt = stmt.where(Company.tags.ilike(f"%{tag}%"))
    stmt = stmt.where(*_lead_filter({"q": q, "owner": owner, **note_f}))
    quality = case({"A": 0, "B": 1, "C": 2}, value=Company.tier, else_=3)
    order = {
        "quality": [quality, Company.fit.is_(None), Company.score.desc().nullslast()],
        "score": [Company.score.desc().nullslast()],
        "recent": [case((Company.id.in_(due_ids), 0), else_=1), Company.updated_at.desc()],
        "new": [Company.created_at.desc()],
        "old": [Company.created_at],
        "name": [Company.name],
        "country": [Company.country.nullslast(), quality],
        "status": [Company.status, quality],
    }.get(sort, [quality])
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    from sqlalchemy.orm import configure_mappers, selectinload
    configure_mappers()
    rows = db.scalars(stmt.options(selectinload(Company.socials), selectinload(Company.contacts),
                                   selectinload(Company.signals), selectinload(Company.notes))
                      .order_by(*([] if campaign else [Company.campaign.nullslast()]), *order, Company.id.desc())
                      .limit(500)).all()
    countries = sorted({c for (c,) in db.execute(select(Company.country).distinct()).all() if c})
    about = [] if manager else campaigns.about(db)
    return render(request, db, "leads.html", about=about, cur=campaign, switch=campaigns.switcher(db, done), rows=[campaigns.card(c) for c in rows], countries=countries, total=total, sorts=LEAD_SORTS,
                  f={"stage": stage, "country": country, "signal": signal,
                                    "q": q, **note_f, "sort": sort, "analyzed": analyzed, "niche": niche,
                                    "campaign": campaign, "owner": owner})


@app.post("/leads/bulk-status", dependencies=[Depends(auth)])
async def leads_bulk_status(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    status = form.get("status") or ""
    ids = [int(x) for x in form.getlist("ids")]
    if status in STATUS_LABELS and ids:
        for c in db.scalars(select(Company).where(Company.id.in_(ids))).all():
            campaigns_mod.set_status(db, c, status)
            if status in ("meeting", "won", "lost"):
                db.add(Event(company_id=c.id, kind=status))
            if status in ("won", "lost", "meeting", "disqualified", "unsubscribed"):
                for m in c.messages:
                    if m.status in ("draft", "approved"):
                        m.status = "cancelled"
        db.commit()
    return back(request, request.headers.get("referer") or "/leads",
                f"Статус «{STATUS_LABELS.get(status, status)}» у {len(ids)} лидов")


@app.get("/leads/{cid}", response_class=HTMLResponse, dependencies=[Depends(auth)])
def lead(request: Request, cid: int, db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        return back(request, "/leads", "Компания не найдена")
    events = db.scalars(select(Event).where(Event.company_id == cid).order_by(Event.created_at.desc())).all()
    task = (metrics_mod.task_list(db, only_ids=[cid]) or [None])[0]
    from . import campaigns
    camp = campaigns.get(c.campaign)
    from .models import ThreadMessage
    thread = db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == cid, ThreadMessage.status != "draft")
                        .order_by(ThreadMessage.created_at.desc(), ThreadMessage.id.desc())).all()
    repeat = next((x["sent_at"] for x in campaigns._repeat(db, [Company.id == cid])), None)
    return render(request, db, "lead.html", thread=thread, repeat=repeat, c=c, events=events, task=task, camp=camp,
                  card=campaigns.card(c) if camp else None,
                  audit_url=f"{settings.public_base_url}/a/{c.audit_token}")


@app.post("/leads/add", dependencies=[Depends(auth)])
def lead_add(request: Request, domain: str = Form(...), country: str = Form(""), db: Session = Depends(get_db)):
    from .collectors.common import upsert_company
    from .utils import domain_from_url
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


@app.post("/leads/{cid}/status", dependencies=[Depends(auth)])
def lead_status(request: Request, cid: int, status: str = Form(...), next: str = Form(""),
                db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    allowed = STATUS_LABELS if request.state.user.role == "superadmin" else team_mod.MANAGER_STATUSES
    if c and status in allowed:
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


@app.post("/leads/{cid}/sent", dependencies=[Depends(auth)])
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
    from .models import ThreadMessage
    rows = db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == cid, ThreadMessage.channel == channel,
                                                  ThreadMessage.status != "draft")
                      .order_by(ThreadMessage.created_at, ThreadMessage.id)).all()
    return [{"direction": m.direction, "text": m.text} for m in rows]


def _draft_next(db: Session, c: Company, channel: str) -> dict:
    from . import ai
    from .models import ThreadMessage
    for d in db.scalars(select(ThreadMessage).where(ThreadMessage.company_id == c.id, ThreadMessage.channel == channel,
                                                    ThreadMessage.status == "draft")).all():
        db.delete(d)
    data = ai.next_message(c, channel, _thread_history(db, c.id, channel))
    if data.get("message"):
        db.add(ThreadMessage(company_id=c.id, channel=channel, direction="out", text=data["message"], status="draft",
                             meta={k: data.get(k) for k in ("intent", "stage", "note_ru")}))
    return data


@app.post("/leads/{cid}/reply", dependencies=[Depends(auth)])
def lead_reply(request: Request, cid: int, channel: str = Form(...), text: str = Form(...), next: str = Form(""),
               db: Session = Depends(get_db)):
    """Ответ клиента, вставленный вручную: сохраняем в переписку и пишем наш следующий ответ (ближе к продаже)."""
    from .models import ThreadMessage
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


@app.post("/leads/{cid}/thread/{mid}/sent", dependencies=[Depends(auth)])
def thread_sent(request: Request, cid: int, mid: int, text: str = Form(""), next: str = Form(""),
                db: Session = Depends(get_db)):
    from .models import ThreadMessage
    m = db.get(ThreadMessage, mid)
    if m and m.company_id == cid:
        if text.strip():
            m.text = text.strip()[:5000]
        m.status, m.sent_at, m.created_at = "sent", utcnow(), utcnow()
        db.add(Event(company_id=cid, kind="manual_sent", meta={"channel": m.channel, "thread": True}))
        db.commit()
    return back(request, next or f"/leads/{cid}", "Отмечено: ответ отправлен. Когда клиент ответит — вставьте его ответ")


@app.post("/leads/{cid}/thread/{mid}/regen", dependencies=[Depends(auth)])
def thread_regen(request: Request, cid: int, mid: int, next: str = Form(""), db: Session = Depends(get_db)):
    from .models import ThreadMessage
    m = db.get(ThreadMessage, mid)
    c = db.get(Company, cid)
    if m and c and m.company_id == cid:
        _draft_next(db, c, m.channel)
        db.commit()
    return back(request, next or f"/leads/{cid}", "Сообщение написано заново")


@app.post("/leads/{cid}/thread/{mid}/delete", dependencies=[Depends(auth)])
def thread_delete(request: Request, cid: int, mid: int, next: str = Form(""), db: Session = Depends(get_db)):
    from .models import ThreadMessage
    m = db.get(ThreadMessage, mid)
    if m and m.company_id == cid:
        db.delete(m)
        db.commit()
    return back(request, next or f"/leads/{cid}", "Сообщение удалено из переписки")


@app.get("/leads/{cid}/shot.jpg", dependencies=[Depends(auth)])
def lead_shot(cid: int, db: Session = Depends(get_db)):
    import base64
    from fastapi.responses import Response
    from .models import Shot
    s = db.get(Shot, cid)
    if s and s.url:
        return RedirectResponse(s.url)
    if not s or not s.data:
        return Response(status_code=404)
    from .shots import media_type
    return Response(base64.b64decode(s.data), media_type=media_type(s.data),
                    headers={"Cache-Control": "private, max-age=86400"})


@app.post("/leads/{cid}/regen", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/dm-link", dependencies=[Depends(auth)])
def lead_dm_link(request: Request, cid: int, url: str = Form(...), name: str = Form(""), title: str = Form(""),
                 next: str = Form(""), db: Session = Depends(get_db)):
    """Вы нашли ЛПРа сами (LinkedIn, X, Telegram, WhatsApp): сохраняем контакт, пишем сообщения — лид в задачах."""
    from .collectors.local_business import add_social
    from .people import best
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


@app.post("/leads/{cid}/check", dependencies=[Depends(auth)])
def lead_check(request: Request, cid: int, key: str = Form(...), value: str = Form(""), next: str = Form("/"),
               db: Session = Depends(get_db)):
    """Ручная проверка лида кампании: реклама, соцсети, контакт ЛПРа. Сила пересчитывается сразу."""
    from . import campaigns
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
            from .collectors.tr_logistics import reject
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


@app.post("/leads/{cid}/signal", dependencies=[Depends(auth)])
def lead_signal(request: Request, cid: int, type: str = Form(""), url: str = Form(""), remove: int = Form(0), next: str = Form("/"),
                db: Session = Depends(get_db)):
    """Сигнал, который человек увидел в LinkedIn. Отмеченный по ошибке можно убрать."""
    from .collectors.common import add_signal
    from .models import Signal
    c = db.get(Company, cid)
    to = next if next.startswith("/") and not next.startswith("//") else "/"
    if not c or not campaigns_mod.get(c.campaign):
        return back(request, "/", "Лид не найден")
    if remove:
        s = db.get(Signal, remove)
        if s and s.company_id == cid and (s.detail or {}).get("by") == "me":
            db.delete(s)
    elif type in campaigns_mod.MARKS:
        url = url.strip()[:500]
        url = url if url.startswith(("https://", "http://")) else None
        for old in [s for s in c.signals if s.type == type and (s.detail or {}).get("by") == "me"]:
            db.delete(old)
        db.flush()
        add_signal(db, c, type, SIGNAL_LABELS[type], {"verified": True, "source_kind": "origin", "by": "me", "open": type == "system_hire"}, url, 0.8)
    else:
        return back(request, to)
    db.flush()
    db.refresh(c, ["signals"])
    campaigns_mod.apply(c)
    db.commit()
    return back(request, to, f"{c.name}: сохранено, сила {c.score:.0f}")


def _camp_update(c: Company, **fields) -> None:
    c.audit = {**(c.audit or {}), "camp": {**campaigns_mod.data(c), **fields}}


@app.post("/leads/{cid}/contact-sent", dependencies=[Depends(auth)])
def contact_sent(request: Request, cid: int, contact: str = Form(...), on: str = Form("1"), next: str = Form("/"),
                 text: str = Form(""), db: Session = Depends(get_db)):
    """Галочка «Отправлено» у контакта. Статус лида человек меняет сам."""
    from .models import ThreadMessage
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


@app.post("/leads/{cid}/contact-add", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/texts", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/log", dependencies=[Depends(auth)])
def lead_log(request: Request, cid: int, text: str = Form(...), direction: str = Form("in"), channel: str = Form("linkedin"),
             next: str = Form(""), db: Session = Depends(get_db)):
    """Запись переписки или итога звонка вручную: что написали мы и что ответил клиент. AI не вызывается."""
    from .models import ThreadMessage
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


# ------------------------------------------------------------------ команда

def _member(db: Session, uid: int):
    from .models import User
    return db.get(User, uid)


@app.get("/stats", response_class=HTMLResponse, dependencies=[Depends(auth)])
def stats_page(request: Request, db: Session = Depends(get_db)):
    """Сколько отправлено. Менеджер видит себя, суперадмин — всех."""
    me = request.state.user
    if me.role != "superadmin":
        return render(request, db, "stats.html", total=team_mod.sent_counts(db, me.id).get(me.id, [0, 0, 0]), people=[])
    counts, who = team_mod.sent_counts(db), team_mod.names(db)
    people = [(i, who.get(i), counts.get(i, [0, 0, 0])) for i in who]
    lost = [v for i, v in counts.items() if i not in who]     # отправляли те, кого уже удалили
    if lost:
        people.append((None, None, [sum(x) for x in zip(*lost)]))
    people.sort(key=lambda p: (-p[2][1], -p[2][2], p[1] or "я"))
    return render(request, db, "stats.html", total=[sum(x) for x in zip(*(p[2] for p in people))], people=people)


@app.get("/campaigns", response_class=HTMLResponse, dependencies=[Depends(auth)])
def campaigns_page(request: Request, c: str = "", tab: str = "search", db: Session = Depends(get_db)):
    """Как искали и как считается сила: запрос, фильтры, веса и схема. Только для суперадмина."""
    camps = campaigns_mod.all_campaigns()
    k = campaigns_mod.get(c or request.session.get("campaign")) or camps[0]
    return render(request, db, "campaigns.html", camps=camps, k=k, o=campaigns_mod.overview(db, k),
                  tab="signals" if tab == "signals" else "search", single=campaigns_mod.SINGLE_MANUAL, paid=paid_mod.status(db), ins=paid_mod.insights(db, k))


@app.get("/team", response_class=HTMLResponse, dependencies=[Depends(auth)])
def team_page(request: Request, db: Session = Depends(get_db)):
    from .models import User
    users = db.scalars(select(User).order_by(User.active.desc(), User.name)).all()
    free = dict(db.execute(select(Company.campaign, func.count()).where(
        Company.owner_id.is_(None), Company.is_demo.is_(False), Company.status.notin_(team_mod.CLOSED))
        .group_by(Company.campaign)).all())
    return render(request, db, "team.html", users=users, stats=team_mod.stats(db, [u.id for u in users]), free=free)


def _password_error(password: str) -> str | None:
    return f"Пароль: от {team_mod.MIN_PASSWORD} до 200 символов" if not team_mod.MIN_PASSWORD <= len(password) <= 200 else None


def _login_error(db: Session, login: str, uid: int | None = None) -> str | None:
    from .models import User
    if not team_mod.valid_login(login):
        return "Логин: латиницей, от 3 символов, без пробелов"
    taken = db.scalar(select(User.id).where(User.login == login))
    return f"Логин {login} уже занят" if taken and taken != uid else None


@app.post("/team/add", dependencies=[Depends(auth)])
def team_add(request: Request, name: str = Form(...), login: str = Form(...), password: str = Form(...),
             role: str = Form("manager"), db: Session = Depends(get_db)):
    from .models import User
    name, login = name.strip()[:80], login.strip().lower()
    error = "Укажите имя" if not name or role not in team_mod.ROLES else _login_error(db, login) or _password_error(password)
    if error:
        return back(request, "/team", f"Не добавлено. {error}")
    u = User(name=name, login=login, role=role, active=True, session_ver=0)
    team_mod.set_password(u, password)
    db.add(u)
    db.commit()
    return back(request, "/team", f"{name}: добавлен(а), можно входить")


@app.post("/team/{uid}/access", dependencies=[Depends(auth)])
def team_access(request: Request, uid: int, login: str = Form(...), password: str = Form(""), db: Session = Depends(get_db)):
    """Логин и пароль меняет только суперадмин. Пустой пароль — оставить прежний."""
    u, login = _member(db, uid), login.strip().lower()
    if not u:
        return back(request, "/team", "Сотрудник не найден")
    error = _login_error(db, login, uid) or (_password_error(password) if password else None)
    if error:
        return back(request, f"/team/{uid}#access", f"Не сохранено. {error}")
    u.login = login
    if password:
        team_mod.set_password(u, password)
    db.commit()
    if password and request.state.real.id == uid:             # сменил свой пароль: из этого окна не выкидываем
        request.session["ver"] = u.session_ver
    return back(request, f"/team/{uid}", f"{u.name}: логин и пароль сохранены" if password else f"{u.name}: логин сохранён")


@app.post("/team/assign-campaign", dependencies=[Depends(auth)])
def team_assign_campaign(request: Request, campaign: str = Form(...), user: str = Form(""), scope: str = Form("free"),
                         db: Session = Depends(get_db)):
    """Целая кампания сотруднику: только свободные лиды или все, включая уже назначенных другим."""
    u = _member(db, int(user)) if user.isdigit() else None
    camp = campaigns_mod.get(campaign)
    if not u or not u.active or not camp:
        return back(request, "/team", "Выберите сотрудника и кампанию")
    q = select(Company).where(Company.campaign == campaign, Company.is_demo.is_(False), Company.status.notin_(team_mod.CLOSED))
    if scope != "all":
        q = q.where(Company.owner_id.is_(None))
    n = team_mod.assign(db, list(db.scalars(q)), u.id)
    return back(request, "/team", f"{u.name}: назначено лидов {n}, кампания «{camp['name']}»")


@app.get("/team/{uid}", response_class=HTMLResponse, dependencies=[Depends(auth)])
def team_member(request: Request, uid: int, period: str = "30", db: Session = Depends(get_db)):
    u = _member(db, uid)
    if not u:
        return back(request, "/team", "Сотрудник не найден")
    period = period if period in team_mod.PERIODS else "30"
    leads = db.scalars(select(Company).where(Company.owner_id == uid, Company.is_demo.is_(False))
                       .order_by(Company.score.desc().nullslast()).limit(300)).all()
    return render(request, db, "member.html", u=u, period=period, periods=team_mod.PERIODS, leads=leads,
                  s=team_mod.stats(db, [uid], None if period == "all" else int(period))[uid],
                  activity=team_mod.activity(db, uid))


@app.post("/team/{uid}/{action}", dependencies=[Depends(auth)])
def team_action(request: Request, uid: int, action: str, value: str = Form(""), next: str = Form(""), db: Session = Depends(get_db)):
    u, url = _member(db, uid), "/team" if next == "/team" else f"/team/{uid}"
    if not u:
        return back(request, "/team", "Сотрудник не найден")
    if action in ("role", "active", "delete") and request.state.real.id == uid:
        return back(request, url, "Свои права и доступ менять нельзя: попросите другого суперадмина")
    if action == "view-as":
        if not u.active or u.role != "manager":
            return back(request, url, "Посмотреть можно только от лица активного менеджера")
        request.session["view_as"] = uid
        request.session.pop("campaign", None)
        return back(request, "/")
    if action == "delete":
        name, n = u.name, team_mod.delete_user(db, u)
        return back(request, "/team", f"{name}: удалён. Его лиды теперь без менеджера: {n}" if n else f"{name}: удалён")
    if action == "role" and value in team_mod.ROLES:
        u.role, msg = value, f"{u.name}: {team_mod.ROLES[value].lower()}"
    elif action == "active":
        u.active = value == "1"
        u.session_ver = (u.session_ver or 0) + 1              # сразу выкидываем со всех устройств
        msg = f"{u.name}: " + ("разблокирован" if u.active else "заблокирован, все входы закрыты")
    elif action == "transfer":
        to = _member(db, int(value)) if value.isdigit() else None
        if value and (not to or not to.active):
            return back(request, url, "Выберите активного сотрудника")
        n = team_mod.assign(db, list(db.scalars(select(Company).where(Company.owner_id == uid))), to.id if to else None)
        msg = f"Передано лидов: {n}" if to else f"Снято назначение у лидов: {n}"
    else:
        return back(request, url, "Действие не выполнено")
    db.commit()
    return back(request, url, msg)


@app.post("/view-as/stop")
def view_as_stop(request: Request):
    uid = request.session.pop("view_as", None)
    return back(request, f"/team/{uid}" if uid else "/")


async def _assign_to(db: Session, ids: list[int], user: str):
    """(сколько изменилось, имя) или None, если такого сотрудника нет."""
    u = _member(db, int(user)) if user.isdigit() else None
    if user and (not u or not u.active):
        return None
    leads = list(db.scalars(select(Company).where(Company.id.in_(ids)))) if ids else []
    return team_mod.assign(db, leads, u.id if u else None), u.name if u else ""


@app.post("/leads/bulk-assign", dependencies=[Depends(auth)])
async def leads_bulk_assign(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    if form.get("user") == "-" or not form.getlist("ids"):
        return back(request, request.headers.get("referer") or "/leads", "Отметьте лидов и выберите сотрудника")
    res = await _assign_to(db, [int(x) for x in form.getlist("ids") if str(x).isdigit()], str(form.get("user") or ""))
    return back(request, request.headers.get("referer") or "/leads", "Сотрудник не найден" if res is None else
                f"{res[1]}: назначено лидов {res[0]}" if res[1] else f"Снято назначение у лидов: {res[0]}")


@app.post("/leads/{cid}/assign", dependencies=[Depends(auth)])
async def lead_assign(request: Request, cid: int, user: str = Form(""), next: str = Form("/"), db: Session = Depends(get_db)):
    res = await _assign_to(db, [cid], user)
    if (r := saved(request, res is not None)):
        return r
    return back(request, next if next.startswith("/") else "/", "Сотрудник не найден" if res is None else
                f"Лид назначен: {res[1]}" if res[1] else "Назначение снято")


# ------------------------------------------------------------------ приложение на телефон (PWA)

@app.get("/install", response_class=HTMLResponse, dependencies=[Depends(auth)])
def install_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "install.html")


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "Leads", "short_name": "Leads", "id": "/", "start_url": "/", "scope": "/",
        "display": "standalone", "background_color": "#121417", "theme_color": "#121417",
        "icons": [{"src": f"/static/logo-{'mask-' if p == 'maskable' else ''}{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p}
                  for n in (192, 512) for p in ("any", "maskable")]}, media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    from fastapi.responses import FileResponse
    return FileResponse(BASE_DIR / "app" / "static" / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.post("/leads/{cid}/no-dm", dependencies=[Depends(auth)])
def lead_no_dm(request: Request, cid: int, next: str = Form(""), db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if c and "нет ЛПР" not in c.tag_list:
        c.tags = ", ".join(c.tag_list + ["нет ЛПР"])
        db.commit()
    return back(request, next or "/", f"{c.name if c else ''}: помечено «нет ЛПР», из списка поиска убрано")


@app.post("/leads/{cid}/awaiting", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/next", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/deal", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/followup", dependencies=[Depends(auth)])
def lead_followup(request: Request, cid: int, next: str = Form("/"), db: Session = Depends(get_db)):
    """Тексты для повторного касания во всех каналах."""
    from . import ai
    c = db.get(Company, cid)
    if c:
        kinds = [ch["kind"] for ch in channels_mod.available(c) if ch["kind"] != "form"]
        brief = dict(c.brief or {})
        brief["msgs_fu"] = ai.channel_followups(c, brief, kinds, brief.get("msgs") or {})
        c.brief = brief
        db.commit()
    return back(request, next if next.startswith("/") else "/", "Тексты для повторного касания готовы")


@app.get("/pipeline", response_class=HTMLResponse, dependencies=[Depends(auth)])
def pipeline_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "pipeline.html", cols=metrics_mod.pipeline_board(db))


@app.post("/api/status/{cid}", dependencies=[Depends(auth)])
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


@app.get("/leads.csv", dependencies=[Depends(auth)])
def leads_csv(request: Request, db: Session = Depends(get_db)):
    import csv
    import io

    from fastapi.responses import Response
    from .people import best as best_person
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["company", "domain", "country", "niche", "score", "status", "tags", "decision_maker",
                "title", "linkedin", "emails", "next_step", "next_at", "deal_value", "last_note"])
    statuses = [s for s in request.query_params.getlist("status") if s]
    stmt = select(Company).where(Company.is_demo.is_(False), or_(Company.fit.isnot(None), Company.campaign.isnot(None)))
    cur = _pick_campaign(request)
    if cur:
        stmt = stmt.where(Company.campaign.is_(None) if cur == "none" else Company.campaign == cur)
    if statuses:
        stmt = stmt.where(Company.status.in_(statuses))
    if request.query_params.get("stage") in campaigns_mod.STAGES:
        stmt = stmt.where(Company.status.in_(campaigns_mod.STAGES[request.query_params["stage"]][1]))
    for c in db.scalars(stmt.order_by(Company.score.desc()).limit(5000)).all():
        p = best_person(c) or {}
        w.writerow([c.name, c.domain, c.country, niches_mod.label(c.niche),
                    round(c.score or 0), STATUS_LABELS.get(c.status, c.status), c.tags or "", p.get("name") or "",
                    p.get("title") or "", p.get("linkedin") or "", " ".join(ct.email for ct in c.contacts[:3]),
                    c.next_step or "", c.next_at.strftime("%Y-%m-%d") if c.next_at else "",
                    (c.audit or {}).get("deal_value") or "", c.notes[0].text if c.notes else ""])
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=leads.csv"})


@app.get("/deliverability", response_class=HTMLResponse, dependencies=[Depends(auth)])
def deliverability_page(request: Request, domain: str = "", db: Session = Depends(get_db)):
    from .deliverability import check_domain
    domains = [domain.strip().lower()] if domain.strip() else sorted({b["email"].split("@")[1]
                                                                      for b in settings.mailboxes if "@" in b.get("email", "")})
    return render(request, db, "deliverability.html", results=[check_domain(d) for d in domains if d], domain=domain)


@app.post("/leads/{cid}/notfound", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/note", dependencies=[Depends(auth)])
def lead_note(request: Request, cid: int, next: str = Form("/"), db: Session = Depends(get_db)):
    """Подготовить заметку для LinkedIn (если AI ещё не сделал её при обработке)."""
    c = db.get(Company, cid)
    if c:
        c.brief = pipeline.with_channel_messages(c, dict(c.brief or {}))
        db.commit()
    return back(request, next if next.startswith("/") else "/", "Сообщения для всех каналов готовы")


@app.post("/leads/{cid}/tags", dependencies=[Depends(auth)])
def lead_tags(request: Request, cid: int, tags: str = Form(""), add: str = Form(""), next: str = Form(""),
              db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if c:
        items = [i18n.untag(request, t.strip()) for t in (tags.split(",") if not add else c.tag_list + [add]) if t.strip()]
        c.tags = ", ".join(dict.fromkeys(items))[:500] or None
        db.commit()
    return back(request, next if next.startswith("/") else f"/leads/{cid}", "Теги сохранены")


AUDIO_TYPES = {"audio/mp4", "audio/webm", "audio/ogg", "audio/aac", "audio/mpeg", "audio/wav", "audio/amr", "audio/3gpp"}
AUDIO_MAX = 4 * 1024 * 1024          # за один запрос
AUDIO_STATES = {"full", "error", "cut"}


def _note_time(at: float):
    from datetime import timezone
    now = utcnow()
    try:
        t = datetime.fromtimestamp(at / 1000, timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        return now
    return t if now - timedelta(days=90) < t < now else now


def _note_new(db: Session, request: Request, uid: str, lead: int, **fields):
    """Новая заметка с телефона. None — нельзя. Та же заметка из двух окон создаётся один раз."""
    from sqlalchemy.exc import IntegrityError
    from .models import LeadNote
    if not re.fullmatch(r"[0-9a-f-]{16,40}", uid) or not team_mod.may_note(db, request.state.user, lead):
        return None
    n = LeadNote(company_id=lead, uid=uid, user_id=request.state.real.id, **fields)
    try:
        db.add(n)
        db.commit()
        return n
    except IntegrityError:
        db.rollback()
        return db.scalar(select(LeadNote).where(LeadNote.uid == uid))


@app.post("/notes/audio", dependencies=[Depends(auth)])
def note_audio_part(request: Request, uid: str = Form(...), me: int = Form(...), lead: int = Form(...), at: float = Form(...),
                    start: int = Form(...), count: int = Form(...), secs: int = Form(0), mime: str = Form(""), kind: str = Form(""),
                    audio: UploadFile = File(...), db: Session = Depends(get_db)):
    """Очередная часть голосовой записи. Отвечаем, сколько кусочков уже есть: телефон продолжит с этого места."""
    from sqlalchemy.exc import IntegrityError
    from .db import db_full
    from .models import LeadNote, NoteAudioPart
    if me != request.state.real.id:
        return JSONResponse({"ok": False}, status_code=409)
    data = audio.file.read(AUDIO_MAX + 1)
    if not data or len(data) > AUDIO_MAX or mime not in AUDIO_TYPES or not 0 < count <= 5000:
        return JSONResponse({"ok": False}, status_code=400)
    if db_full():
        return JSONResponse({"ok": False}, status_code=507)
    n = db.scalar(select(LeadNote).where(LeadNote.uid == uid))
    if n is None:
        n = _note_new(db, request, uid, lead, text="", audio_secs=max(1, secs), audio_mime=mime, created_at=_note_time(at),
                      audio_kind="call" if kind == "call" else None)
    if n is None or n.user_id != me:
        return JSONResponse({"ok": False}, status_code=403)
    nid = n.id
    have = lambda: db.scalar(select(func.coalesce(func.sum(NoteAudioPart.count), 0)).where(NoteAudioPart.note_uid == uid))
    if start == have():
        n.audio_secs, n.audio_mime = max(n.audio_secs or 1, min(secs, 11000)), mime
        db.add(NoteAudioPart(note_uid=uid, start=start, count=count, data=data))
        try:
            db.commit()
        except IntegrityError:                                # эту часть только что принял другой запрос
            db.rollback()
    return {"ok": True, "id": nid, "have": have()}


@app.post("/notes/sync", dependencies=[Depends(auth)])
def note_sync(request: Request, uid: str = Form(...), me: int = Form(...), lead: int = Form(...), at: float = Form(...),
              text: str = Form(""), hidden: str = Form(""), secs: int = Form(0), state: str = Form(""),
              audio: UploadFile | None = File(None), db: Session = Depends(get_db)):
    """Заметка с телефона, в том числе записанная без сети. Можно прислать повторно: вторая не появится."""
    from .models import LeadNote, NoteAudio
    if me != request.state.real.id:                           # на телефоне уже вошёл другой сотрудник
        return JSONResponse({"ok": False}, status_code=409)
    n = db.scalar(select(LeadNote).where(LeadNote.uid == uid))
    if n is None:
        data, mime = (audio.file.read(AUDIO_MAX + 1), (audio.content_type or "").split(";")[0]) if audio else (b"", "")
        text = text.strip()[:5000]
        if (data and (len(data) > AUDIO_MAX or mime not in AUDIO_TYPES)) or not (data or text):
            return JSONResponse({"ok": False}, status_code=400)
        n = _note_new(db, request, uid, lead, text=text, created_at=_note_time(at),
                      audio_secs=max(1, min(secs, 600)) if data else None)
        if n is not None and data and db.get(NoteAudio, n.id) is None:
            db.add(NoteAudio(note_id=n.id, mime=mime, data=data))
            db.commit()
    if n is None or n.user_id != me:
        return JSONResponse({"ok": False}, status_code=403)
    if n.audio_mime:                                          # части уже пришли через /notes/audio, запись закончена
        n.audio_secs = max(1, min(secs or n.audio_secs, 11000))
        n.audio_state = state if state in AUDIO_STATES else None
    if hidden and not n.hidden_at:
        n.hidden_at = utcnow()
    db.commit()
    return {"ok": True, "id": n.id}


@app.post("/notes/{nid}/hide", dependencies=[Depends(auth)])
def note_hide(request: Request, nid: int, me: int = Form(...), db: Session = Depends(get_db)):
    """Сотрудник удалил заметку у себя. На сервере она остаётся, её видит суперадмин."""
    from .models import LeadNote
    if me != request.state.real.id:
        return JSONResponse({"ok": False}, status_code=409)
    n = db.get(LeadNote, nid)
    if not n or n.user_id != me:
        return JSONResponse({"ok": False}, status_code=403)
    n.hidden_at = n.hidden_at or utcnow()
    db.commit()
    return {"ok": True}


@app.get("/notes/{nid}/audio", dependencies=[Depends(auth)])
def note_audio(nid: int, db: Session = Depends(get_db)):
    """Запись целиком. Читаем из базы по одной части, чтобы три часа голоса не заняли память сервера."""
    from fastapi.responses import Response, StreamingResponse
    from .models import LeadNote, NoteAudio, NoteAudioPart
    head = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    n = db.get(LeadNote, nid)
    parts = db.execute(select(NoteAudioPart.id, func.length(NoteAudioPart.data)).where(NoteAudioPart.note_uid == n.uid)
                       .order_by(NoteAudioPart.start)).all() if n and n.audio_mime else []
    if parts:
        def body():
            with SessionLocal() as own:
                for pid, _ in parts:
                    yield own.scalar(select(NoteAudioPart.data).where(NoteAudioPart.id == pid))
        return StreamingResponse(body(), media_type=n.audio_mime, headers={**head, "Content-Length": str(sum(x for _, x in parts))})
    a = db.get(NoteAudio, nid)
    return Response(a.data, media_type=a.mime, headers=head) if a else Response(status_code=404)


@app.get("/notes/{nid}/text", dependencies=[Depends(auth)])
def note_text(nid: int, db: Session = Depends(get_db)):
    from . import speech
    from .models import LeadNote, NoteText
    n = db.get(LeadNote, nid)
    return speech.view(n, db.get(NoteText, nid)) if n else JSONResponse({"ok": False}, status_code=404)


@app.post("/notes/{nid}/text", dependencies=[Depends(auth)])
def note_text_step(nid: int, lang: str = Form(""), db: Session = Depends(get_db)):
    """Один шаг: распознать следующие 5 минут или перевести следующий кусок. Телефон повторяет, пока не готово."""
    from . import speech
    from .models import LeadNote, NoteText
    n = db.get(LeadNote, nid)
    if not n or not (n.audio_secs or n.source) or lang not in ("", *speech.NAMES):
        return JSONResponse({"ok": False, "why": "bad"}, status_code=400)
    if n.source and db.get(NoteText, nid) is None:          # жалоба уже текст, её только переводим
        db.add(NoteText(note_id=nid, text=n.text, done=True, lang="tr" if n.source.startswith("Şikayetvar") else None,
                        tr={"ru": {"pos": len(n.text), "text": n.ru, "done": True}} if n.ru else {}))
        db.commit()
    try:
        t = speech.to_text(db, n)
        if lang and t.done and lang != t.lang:
            t = speech.translate(db, t, lang)
        return speech.view(n, t)
    except speech.SpeechError as e:
        db.rollback()
        return {**speech.view(n, db.get(NoteText, nid)), "ok": False, "why": e.why, "wait": e.wait}


@app.get("/awaiting", response_class=HTMLResponse, dependencies=[Depends(auth)])
def awaiting_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "awaiting.html", tasks=metrics_mod.awaiting(db))


@app.get("/sent", response_class=HTMLResponse, dependencies=[Depends(auth)])
def sent_page(request: Request, tag: str = "", status: str = "", db: Session = Depends(get_db)):
    rows = metrics_mod.sent_leads(db, tag, status)
    tags = sorted({t for r in rows for t in r["c"].tag_list})
    return render(request, db, "sent.html", rows=rows, tags=tags, f={"tag": tag, "status": status})


@app.get("/api/top-leads")
def api_top_leads(token: str = "", limit: int = 30, db: Session = Depends(get_db)):
    """Сводка ручных задач (только ЛПР с соцсетью или мессенджером) — для проверки без входа в админку."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    items = metrics_mod.task_list(db, limit=min(limit, 100))
    return {"ok": True, "count": len(items), "leads": [{
        "id": t["c"].id, "name": t["brand"], "domain": t["c"].domain, "country": t["c"].country,
        "score": round(t["c"].score or 0), "tier": t["c"].tier, "status": t["c"].status, "owner": t["owner"],
        "niche": t["c"].niche, "dm": [{"kind": ch["kind"], "handle": ch["handle"], "verified": bool(ch.get("verified"))}
               for ch in t["channels"] if ch.get("dm")],
        "has_text": bool(t["has_msgs"]), "shot": bool(t.get("shot"))} for t in items]}


@app.get("/api/lead-state")
def api_lead_state(token: str = "", q: str = "", db: Session = Depends(get_db)):
    """Где лид и почему его нет в задачах: статус, качество, контакт ЛПРа. q — часть названия или домена."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    if len(q.strip()) < 3:
        return JSONResponse({"ok": False, "error": "q: минимум 3 символа"}, status_code=400)
    like = f"%{q.strip().lower()}%"
    rows = db.scalars(select(Company).where(or_(func.lower(Company.name).like(like), Company.domain.like(like)))
                      .limit(10)).all()
    from .people import people_of
    return {"ok": True, "leads": [{
        "id": c.id, "name": c.name, "domain": c.domain, "status": c.status, "tier": c.tier,
        "score": round(c.score or 0), "tags": c.tag_list,
        "people": [p["name"] for p in people_of(c)][:5],
        "dm": [{"kind": ch["kind"], "handle": ch["handle"], "employee": bool(ch.get("employee"))}
               for ch in channels_mod.available(c) if ch["kind"] in channels_mod.DM_SOCIAL],
        "has_dm": channels_mod.has_dm(channels_mod.available(c))} for c in rows]}


@app.get("/api/runs")
def api_runs(token: str = "", kind: str = "", limit: int = 5, db: Session = Depends(get_db)):
    """Последние запуски с журналом — проверить фоновую задачу на сервере без входа в админку."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    from .models import RunLog
    q = select(RunLog).order_by(RunLog.id.desc()).limit(min(limit, 20))
    if kind:
        q = q.where(RunLog.kind == kind)
    return {"ok": True, "runs": [{
        "id": r.id, "kind": r.kind, "status": r.status, "stats": r.stats,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "log_tail": (r.log or "")[-3000:]} for r in db.scalars(q)]}


@app.post("/api/sender")
def api_sender(name: str, title: str = "", token: str = "", db: Session = Depends(get_db)):
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    from .models import KV
    value = {"name": name.strip(), "title": title.strip() or settings.sender_title}
    row = db.get(KV, "sender")
    if row is None:
        db.add(KV(key="sender", value=value))
    else:
        row.value = value
    db.commit()
    _load_sender()
    return JSONResponse({"ok": True, "sender": value, "rewrite_started": pipeline.run_async("rewrite")})


@app.post("/leads/import", dependencies=[Depends(auth)])
async def leads_import(request: Request, db: Session = Depends(get_db)):
    """Загрузка файла с лидами (JSON) из админки. Лиды, которые уже есть, не меняет."""
    import json as jsonlib
    from . import scoring
    from .transfer import import_companies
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


@app.post("/api/import-leads")
async def cron_import(request: Request, token: str = "", db: Session = Depends(get_db)):
    """Перенос уже проанализированных лидов (с компьютера на сервер). Защищён CRON_TOKEN."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    from .transfer import import_companies
    return JSONResponse({"ok": True, **import_companies(db, await request.json())})


@app.post("/leads/{cid}/process", dependencies=[Depends(auth)])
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


@app.post("/leads/{cid}/reply", dependencies=[Depends(auth)])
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


# ------------------------------------------------------------------ review queue

@app.get("/review", response_class=HTMLResponse, dependencies=[Depends(auth)])
def review(request: Request, db: Session = Depends(get_db)):
    from .scoring import priority_key
    drafts = db.scalars(select(Message).where(Message.status == "draft").order_by(Message.created_at)).all()
    drafts.sort(key=lambda m: (0 if m.kind == "reply" else 1, priority_key(m.company)))
    return render(request, db, "review.html", drafts=drafts, footer=outreach.footer())


@app.post("/messages/{mid}/approve", dependencies=[Depends(auth)])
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


@app.post("/messages/{mid}/reject", dependencies=[Depends(auth)])
def reject(request: Request, mid: int, db: Session = Depends(get_db)):
    m = db.get(Message, mid)
    if m:
        m.status = "rejected"
        if m.kind != "reply":
            m.company.status = "manual_review"
        db.commit()
    return back(request, "/review", "Письмо отклонено")


@app.post("/messages/{mid}/regenerate", dependencies=[Depends(auth)])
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


# ------------------------------------------------------------------ replies, suppression

@app.get("/replies", response_class=HTMLResponse, dependencies=[Depends(auth)])
def replies(request: Request, db: Session = Depends(get_db)):
    from .models import Reply
    rows = db.scalars(select(Reply).order_by(Reply.received_at.desc()).limit(300)).all()
    return render(request, db, "replies.html", rows=rows)


@app.get("/suppression", response_class=HTMLResponse, dependencies=[Depends(auth)])
def suppression(request: Request, db: Session = Depends(get_db)):
    rows = db.scalars(select(Suppression).order_by(Suppression.created_at.desc())).all()
    return render(request, db, "suppression.html", rows=rows)


@app.post("/suppression", dependencies=[Depends(auth)])
def suppression_add(request: Request, value: str = Form(...), reason: str = Form(""), db: Session = Depends(get_db)):
    v = value.strip().lower()
    if v and "@" not in v:
        v = "@" + v
    if v and not db.scalar(select(Suppression).where(Suppression.value == v)):
        db.add(Suppression(value=v, reason=reason or "вручную"))
        db.commit()
    return back(request, "/suppression", "Добавлено в стоп-лист")


@app.post("/suppression/{sid}/delete", dependencies=[Depends(auth)])
def suppression_delete(request: Request, sid: int, db: Session = Depends(get_db)):
    s = db.get(Suppression, sid)
    if s:
        db.delete(s)
        db.commit()
    return back(request, "/suppression", "Удалено")


# ------------------------------------------------------------------ runs, settings

@app.get("/runs", response_class=HTMLResponse, dependencies=[Depends(auth)])
def runs(request: Request, db: Session = Depends(get_db)):
    rows = db.scalars(select(RunLog).order_by(RunLog.started_at.desc()).limit(30)).all()
    return render(request, db, "runs.html", rows=rows, kinds=pipeline.RUN_KINDS, paused=pipeline.is_paused())


@app.post("/runs-pause", dependencies=[Depends(auth)])
def runs_pause(request: Request, paused: str = Form(...)):
    pipeline.set_paused(paused == "1")
    return back(request, "/runs", "Автозапуски на паузе" if paused == "1" else "Автозапуски включены")


@app.post("/runs/{kind}", dependencies=[Depends(auth)])
def run_start(request: Request, kind: str):
    if kind not in pipeline.RUN_KINDS:
        return back(request, "/runs")
    ok = pipeline.run_async(kind)
    return back(request, "/" if kind == "collect_tr" else "/campaigns" if kind.startswith("apify") else "/runs", "Задача запущена" if ok else "Уже выполняется другая задача")


@app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(auth)])
def settings_page(request: Request, db: Session = Depends(get_db)):
    from . import notify
    from .messenger import telegram_ready
    return render(request, db, "settings.html", rules=compliance.RULES_TABLE, mailboxes=outreach.mailbox_status(db),
                  notify_bot=notify.bot_ready(db), notify_chat=notify.chat_id(db), tg_account=telegram_ready())


@app.post("/settings/sender", dependencies=[Depends(auth)])
def settings_sender(request: Request, name: str = Form(...), title: str = Form(""), db: Session = Depends(get_db)):
    from .models import KV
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


@app.post("/settings/notify-connect", dependencies=[Depends(auth)])
def notify_connect(request: Request, db: Session = Depends(get_db)):
    from . import notify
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


@app.post("/settings/notify-test", dependencies=[Depends(auth)])
def notify_test(request: Request, db: Session = Depends(get_db)):
    from . import notify
    channel = notify.send(db, "Тест уведомлений лидогенератора: всё работает.")
    return back(request, "/settings", {"bot": "Отправлено ботом", "saved": "Отправлено в «Избранное» Telegram",
                                       "none": "Не отправлено: уведомления не настроены"}[channel])


# ------------------------------------------------------------------ analytics

@app.get("/analytics", response_class=HTMLResponse, dependencies=[Depends(auth)])
def analytics_page(request: Request, db: Session = Depends(get_db)):
    from . import experiments, learning
    data = learning.compute(db)
    return render(request, db, "analytics.html", data=data, experiments=experiments.report(db),
                  angles=experiments.ANGLES, niche_rows=metrics_mod.niche_breakdown(db),
                  speed=metrics_mod.speed_to_lead(db), SIGNAL_LABELS=SIGNAL_LABELS)


# ------------------------------------------------------------------ tenders

@app.get("/tenders", response_class=HTMLResponse, dependencies=[Depends(auth)])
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


@app.post("/tenders/{tid}/status", dependencies=[Depends(auth)])
def tender_status(request: Request, tid: int, status: str = Form(...), db: Session = Depends(get_db)):
    t = db.get(Tender, tid)
    if t and status in TENDER_STATUS:
        t.status = status
        db.add(Event(kind=f"tender_{status}", meta={"tender_id": tid}))
        db.commit()
    return back(request, request.headers.get("referer") or "/tenders", "Статус тендера обновлён")


@app.post("/leads/{cid}/domain", dependencies=[Depends(auth)])
def lead_domain(request: Request, cid: int, domain: str = Form(...), db: Session = Depends(get_db)):
    from .utils import domain_from_url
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


# ------------------------------------------------------------------ messengers

def _manual_queue(db: Session) -> list:
    """Одобренные сообщения, которые отправляет человек (WhatsApp, Instagram, Facebook, Telegram без API)."""
    from . import messenger
    rows = db.scalars(select(ChatMessage).join(Conversation).where(
        ChatMessage.direction == "out", ChatMessage.status == "approved").order_by(ChatMessage.created_at)).all()
    from .scoring import priority_key
    rows = [m for m in rows if not m.conversation.company.archived_at and messenger.is_manual(m.conversation)]
    rows.sort(key=lambda m: priority_key(m.conversation.company))
    return rows


@app.get("/messengers", response_class=HTMLResponse, dependencies=[Depends(auth)])
def messengers_page(request: Request, status: str = "", channel: str = "", db: Session = Depends(get_db)):
    from . import messenger
    greetings = db.scalars(select(ChatMessage).where(ChatMessage.kind == "greeting", ChatMessage.status == "draft")
                           .order_by(ChatMessage.created_at)).all()
    pitches = db.scalars(select(ChatMessage).where(ChatMessage.kind.in_(["pitch", "followup"]),
                                                   ChatMessage.status == "draft").order_by(ChatMessage.created_at)).all()
    from .scoring import priority_key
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


@app.post("/messengers/approve-greetings", dependencies=[Depends(auth)])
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


@app.post("/chat/{mid}/approve", dependencies=[Depends(auth)])
def chat_approve(request: Request, mid: int, text: str = Form(...), db: Session = Depends(get_db)):
    m = db.get(ChatMessage, mid)
    if m:
        m.text, m.status = text.strip(), "approved"
        if m.kind in ("pitch", "followup"):
            m.conversation.status = "pitch_approved"
        db.commit()
    return back(request, request.headers.get("referer") or "/messengers", "Сообщение одобрено")


@app.post("/chat/{mid}/reject", dependencies=[Depends(auth)])
def chat_reject(request: Request, mid: int, db: Session = Depends(get_db)):
    m = db.get(ChatMessage, mid)
    if m:
        m.status = "cancelled"
        if m.kind == "greeting":
            m.conversation.status = "closed"
        db.commit()
    return back(request, request.headers.get("referer") or "/messengers", "Сообщение отклонено")


@app.post("/chat/{mid}/sent", dependencies=[Depends(auth)])
def chat_sent(request: Request, mid: int, db: Session = Depends(get_db)):
    from . import messenger
    m = db.get(ChatMessage, mid)
    if m and m.status == "approved":
        messenger.mark_sent_manually(db, m)
    return back(request, request.headers.get("referer") or "/messengers", "Отмечено как отправленное")


@app.get("/messengers/{cid}", response_class=HTMLResponse, dependencies=[Depends(auth)])
def conversation_page(request: Request, cid: int, db: Session = Depends(get_db)):
    from . import messenger
    conv = db.get(Conversation, cid)
    if not conv:
        return back(request, "/messengers", "Диалог не найден")
    return render(request, db, "conversation.html", conv=conv, c=conv.company, dm_link=messenger.dm_link,
                  manual=messenger.is_manual(conv), labels=messenger.CHANNEL_LABELS,
                  proto_url=f"{settings.public_base_url}/p/{conv.prototype_token}",
                  building=cid in _building)


@app.post("/messengers/{cid}/inbound", dependencies=[Depends(auth)])
def conversation_inbound(request: Request, cid: int, text: str = Form(...), db: Session = Depends(get_db)):
    from . import messenger
    conv = db.get(Conversation, cid)
    if conv:
        messenger.add_inbound(db, conv, text.strip())
    return back(request, f"/messengers/{cid}", "Ответ добавлен — AI подготовил предложение, проверьте его ниже")


@app.post("/messengers/{cid}/repitch", dependencies=[Depends(auth)])
def conversation_repitch(request: Request, cid: int, db: Session = Depends(get_db)):
    from . import messenger
    conv = db.get(Conversation, cid)
    if conv:
        for m in conv.messages:
            if m.status == "draft" and m.direction == "out":
                m.status = "cancelled"
        db.commit()
        messenger.prepare_pitch(db, conv)
    return back(request, f"/messengers/{cid}", "Предложение пересобрано")


@app.post("/messengers/{cid}/status", dependencies=[Depends(auth)])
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
    from . import messenger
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


@app.post("/messengers/{cid}/prototype", dependencies=[Depends(auth)])
def conversation_prototype(request: Request, cid: int):
    import threading
    if cid not in _building:
        _building.add(cid)
        threading.Thread(target=_build_proto, args=(cid,), daemon=True).start()
    return back(request, f"/messengers/{cid}", "AI собирает прототип — обычно 1–3 минуты, обновите страницу")


BOT_UA = ("bot", "crawler", "spider", "preview", "slurp", "facebookexternalhit", "linkedinbot", "slackbot",
          "whatsapp", "telegrambot", "googleimageproxy", "proofpoint", "mimecast", "barracuda", "safelinks")


def _engaged(db: Session, request: Request, company: Company, kind: str, meta: dict | None = None) -> None:
    """Лид открыл наш аудит, прототип или ссылку на запись: событие, сигнал интереса, уведомление."""
    if request.session.get("ok"):  # действия админа не считаем
        return
    ua = request.headers.get("user-agent", "")
    db.add(Event(company_id=company.id, kind=kind, meta={**(meta or {}), "ua": ua[:200]}))
    if any(b in ua.lower() for b in BOT_UA):  # превью почтовых сканеров и мессенджеров — не человек
        db.commit()
        return
    from . import notify, scoring
    from .models import Signal
    company.engaged_at = utcnow()
    sig = next((s for s in company.signals if s.type == "engaged"), None)
    title = {"audit_view": "Открыл наш мини-аудит", "prototype_view": "Открыл прототип",
             "booking_click": "Нажал «Записаться на звонок»"}.get(kind, "Проявил интерес")
    if sig:
        sig.detected_at, sig.title, sig.strength = utcnow(), title, 0.85 if kind == "booking_click" else 0.75
    else:
        db.add(Signal(company=company, type="engaged", title=title, detail={"kind": kind},
                      evidence_url=f"{settings.public_base_url}/leads/{company.id}",
                      strength=0.85 if kind == "booking_click" else 0.75, detected_at=utcnow()))
    db.flush()
    scoring.apply(company)
    db.commit()
    notify.lead_alert(db, company, kind, f"{title}: {company.name} ({company.domain}) — самое время написать")


@app.get("/go/{token}/{target}")
def tracked_go(request: Request, token: str, target: str, db: Session = Depends(get_db)):
    c = db.scalar(select(Company).where(Company.audit_token == token).execution_options(include_archived=True))
    url = {"book": settings.booking_url, "site": f"https://{settings.company_site}"}.get(target)
    if not c or not url:
        return RedirectResponse(f"https://{settings.company_site}", status_code=302)
    _engaged(db, request, c, "booking_click" if target == "book" else "site_click")
    return RedirectResponse(url, status_code=302)


@app.get("/p/{token}", response_class=HTMLResponse)
def prototype_page(request: Request, token: str, db: Session = Depends(get_db)):
    conv = db.scalar(select(Conversation).where(Conversation.prototype_token == token))
    if not conv or not conv.prototype_html:
        return HTMLResponse("Not found", status_code=404)
    _engaged(db, request, conv.company, "prototype_view", {"conversation": conv.id})
    # HTML собран AI из чужого сайта — изолируем: без доступа к cookies и origin админки
    return HTMLResponse(conv.prototype_html, headers={
        "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-forms",
        "X-Robots-Tag": "noindex"})


# ------------------------------------------------------------------ public audit page

@app.get("/a/{token}", response_class=HTMLResponse)
def audit_page(request: Request, token: str, db: Session = Depends(get_db)):
    c = db.scalar(select(Company).where(Company.audit_token == token).execution_options(include_archived=True))
    if not c:
        return HTMLResponse("Not found", status_code=404)
    _engaged(db, request, c, "audit_view")
    from . import ai
    _, cases = ai.load_profile()
    case = next((x for x in cases if x["id"] == (c.brief or {}).get("best_case_id")), None)
    return templates.TemplateResponse(request, "audit.html", {"c": c, "case": case,
                                                               "book_url": f"/go/{c.audit_token}/book"
                                                               if settings.booking_url else None})
