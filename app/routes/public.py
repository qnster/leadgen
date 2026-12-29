"""Открытые страницы: вход, приложение на телефон, анкета, аудит, отписка."""
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, select

from .. import i18n, listing, paid as paid_mod, pipeline, team as team_mod
from ..config import BASE_DIR, settings
from ..models import Company, Contact, Conversation, Event, Suppression
from ..utils import utcnow
from ..web import auth, back, get_db, render, templates

router = APIRouter()


@router.post("/lang")
def set_lang(request: Request, code: str = Form(...), next: str = Form("/")):
    r = back(request, next if next.startswith("/") else "/")
    if code in i18n.LANGS:
        r.set_cookie(i18n.COOKIE, code, max_age=365 * 86400, samesite="lax", secure=request.url.scheme == "https")
    return r


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login")
def login(request: Request, password: str = Form(...), login: str = Form(""), db: Session = Depends(get_db)):
    """Сотрудник входит с логином, владелец — только с паролем ADMIN_PASSWORD."""
    from ..models import User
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
        to = request.session.get("next") or "/"
        team_mod.sign_in(request.session, user)
        return RedirectResponse(to, status_code=303)
    team_mod.failed(key)
    return templates.TemplateResponse(request, "login.html", {"login": login, "error": "Неверный логин или пароль"},
                                      status_code=401)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/healthz")
def healthz():
    return {"ok": True}


@router.get("/version")
def version(db: Session = Depends(get_db)):
    """Какая версия на сервере и сработал ли архив. Без данных о лидах."""
    import os
    from ..db import ARCHIVE_KEY
    from ..models import KV
    row = db.get(KV, ARCHIVE_KEY)
    old = db.scalar(select(func.count(Company.id)).where(Company.created_at < datetime.fromisoformat(row.value["at"]))) \
        if row else None
    return {"commit": os.getenv("RENDER_GIT_COMMIT", "")[:7], "archived": bool(row), "old_leads_hidden": old == 0,
            "paused": pipeline.is_paused(), "running": pipeline._lock.locked(), "apify": paid_mod.ready(), "campaigns": listing.counts(db)}


_INBOUND_HITS: dict[str, list[float]] = {}


@router.get("/start", response_class=HTMLResponse)
def start_page(request: Request, sent: int = 0):
    return templates.TemplateResponse(request, "start.html", {"sent": sent})


@router.post("/start")
def start_submit(request: Request, name: str = Form(""), email: str = Form(""), website: str = Form(""),
                 message: str = Form(""), company_url: str = Form(""), db: Session = Depends(get_db)):
    """Заявка с публичной страницы: новый горячий лид + уведомление. company_url — ловушка для ботов."""
    import time

    from .. import notify
    from ..collectors.common import upsert_company
    from ..models import LeadNote
    from ..utils import domain_from_url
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


@router.get("/privacy", response_class=HTMLResponse)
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


@router.api_route("/u/{token}", methods=["GET", "POST"], response_class=HTMLResponse)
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
    return HTMLResponse("<p style='font-family:sans-serif'>Listeden çıkarıldınız, size bir daha yazmayacağız.<br>You have been unsubscribed. We won't email you again.</p>")


@router.get("/install", response_class=HTMLResponse, dependencies=[Depends(auth)])
def install_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "install.html")


@router.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "Leads", "short_name": "Leads", "id": "/", "start_url": "/", "scope": "/",
        "display": "standalone", "background_color": "#121417", "theme_color": "#121417",
        "icons": [{"src": f"/static/logo-{'mask-' if p == 'maskable' else ''}{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p}
                  for n in (192, 512) for p in ("any", "maskable")]}, media_type="application/manifest+json")


@router.get("/sw.js")
def service_worker():
    from fastapi.responses import FileResponse
    return FileResponse(BASE_DIR / "app" / "static" / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})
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
    from .. import notify, scoring
    from ..models import Signal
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


@router.get("/go/{token}/{target}")
def tracked_go(request: Request, token: str, target: str, db: Session = Depends(get_db)):
    c = db.scalar(select(Company).where(Company.audit_token == token).execution_options(include_archived=True))
    url = {"book": settings.booking_url, "site": f"https://{settings.company_site}"}.get(target)
    if not c or not url:
        return RedirectResponse(f"https://{settings.company_site}", status_code=302)
    _engaged(db, request, c, "booking_click" if target == "book" else "site_click")
    return RedirectResponse(url, status_code=302)


@router.get("/p/{token}", response_class=HTMLResponse)
def prototype_page(request: Request, token: str, db: Session = Depends(get_db)):
    conv = db.scalar(select(Conversation).where(Conversation.prototype_token == token))
    if not conv or not conv.prototype_html:
        return HTMLResponse("Not found", status_code=404)
    _engaged(db, request, conv.company, "prototype_view", {"conversation": conv.id})
    # HTML собран AI из чужого сайта — изолируем: без доступа к cookies и origin админки
    return HTMLResponse(conv.prototype_html, headers={
        "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-forms",
        "X-Robots-Tag": "noindex"})


@router.get("/a/{token}", response_class=HTMLResponse)
def audit_page(request: Request, token: str, db: Session = Depends(get_db)):
    c = db.scalar(select(Company).where(Company.audit_token == token).execution_options(include_archived=True))
    if not c:
        return HTMLResponse("Not found", status_code=404)
    _engaged(db, request, c, "audit_view")
    from .. import ai
    _, cases = ai.load_profile()
    case = next((x for x in cases if x["id"] == (c.brief or {}).get("best_case_id")), None)
    return templates.TemplateResponse(request, "audit.html", {"c": c, "case": case,
                                                               "book_url": f"/go/{c.audit_token}/book"
                                                               if settings.booking_url else None})
