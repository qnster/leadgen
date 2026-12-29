"""Общее для всех страниц: шаблоны, вход и доступ, ответы."""
from fastapi import Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select

from . import (campaigns as campaigns_mod, channels as channels_mod, i18n, listing, niches as niches_mod, paid as paid_mod, pipeline,
               team as team_mod, texts as texts_mod)
from .config import BASE_DIR, settings
from .db import SessionLocal
from .models import Company, CONV_STATUS, REPLY_LABELS, SIGNAL_LABELS, STATUS_LABELS, TAG_SUGGESTIONS, TENDER_STATUS
from .people import people_of as _people_of
from .scoring import explain as explain_score
from .utils import utcnow


CSS_V = str(int(max((BASE_DIR / "app" / "static" / f).stat().st_mtime for f in ("style.css", "leads.js", "notes.js", "notes-queue.js", "desktop.js"))))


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


class Static(StaticFiles):
    """Файлы с ?v= меняются только вместе с адресом, поэтому браузер хранит их год и не спрашивает снова."""
    def file_response(self, full_path, stat_result, scope, status_code=200):
        r = super().file_response(full_path, stat_result, scope, status_code)
        if b"v=" in scope.get("query_string", b""):
            r.headers["cache-control"] = "public, max-age=31536000, immutable"
        return r
templates = Jinja2Templates(directory=BASE_DIR / "app" / "templates")
templates.env.globals.update(explain_score=explain_score, niche_label=niches_mod.label,
                             NICHES=niches_mod.all_niches, CHANNELS=channels_mod.CHANNELS,
                             channels_of=channels_mod.available, TAG_SUGGESTIONS=TAG_SUGGESTIONS)
templates.env.globals.update(voice_of=paid_mod.voice, people_of=_people_of, ALL_CAMPAIGNS=campaigns_mod.all_campaigns,
                             campaign_of=campaigns_mod.get, CAMP_CHECKS=campaigns_mod.CHECKS, CAMP_PARTS=campaigns_mod.PARTS,
                             CONTACT_LABELS=campaigns_mod.CONTACT_LABELS, CONTACT_KINDS=campaigns_mod.CONTACT_KINDS)
templates.env.globals.update(ROLES=team_mod.ROLES, MANAGER_STATUSES=team_mod.MANAGER_STATUSES,
                             STAGES=campaigns_mod.STAGES, STAGE_ICONS=campaigns_mod.STAGE_ICONS, stage_of=campaigns_mod.stage_of)
templates.env.globals.update(TEXT_KINDS=texts_mod.KINDS)
templates.env.globals.update(MIN_PASSWORD=team_mod.MIN_PASSWORD)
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


async def _need_login(request: Request, exc: NeedLogin):
    if request.method == "GET" and request.url.path == "/devices":      # подключение компьютера: после входа вернём на эту же страницу
        request.session["next"] = f"/devices?{request.url.query}"
    return RedirectResponse("/login", status_code=303)


class NoAccess(Exception):
    pass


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


def _html(request: Request, db: Session, name: str, ctx: dict):
    """Шаблон с общими данными. Страницы суперадмина переводим готовыми, см. i18n_admin."""
    user, real = getattr(request.state, "user", None), getattr(request.state, "real", None)
    admin = bool(user and user.role == "superadmin")
    r = templates.TemplateResponse(request, name, {
        "me": user, "real": real, "is_admin": admin, "viewing": bool(real and user and real.id != user.id),
        "team": team_mod.assignable(db) if admin else [], "owner_names": team_mod.names(db), "path": request.url.path, **ctx})
    lang = i18n.pick(request)
    if admin and lang != "ru":
        from . import i18n_admin
        data = i18n.data_of(request)
        r.body = r.render(i18n_admin.page(r.body.decode(), lang, lambda s: i18n.tr(s, lang, data)))
        r.headers["content-length"] = str(len(r.body))
    return r


def fragment(request: Request, db: Session, name: str, **ctx):
    """Кусок страницы для подгрузки: без меню, счётчиков и сообщений."""
    return _html(request, db, name, ctx)


def render(request: Request, db: Session, name: str, **ctx):
    if getattr(request.state, "user", None):      # счётчики на двух вкладках
        if "due" not in ctx:
            ctx["due"] = campaigns_mod.followups(db)
        if "new_n" not in ctx:
            ctx["new_n"] = db.scalar(select(func.count(Company.id)).where(*listing.new(request.state.user.role == "superadmin")))
    return _html(request, db, name, {**ctx, "running": pipeline._lock.locked(), "now_date": utcnow().date(), "css_v": CSS_V,
                                     "desk": settings.desktop or bool(request.scope.get("device")),   # окно программы, в том числе страницы с сервера
                                     "flash": request.session.pop("flash", None)})


def saved(request: Request, ok: bool = True):
    """Ответ для отметок без перезагрузки страницы: лид остаётся на месте, пока её не обновят."""
    return JSONResponse({"ok": ok}, status_code=200 if ok else 400) if request.headers.get("x-ajax") else None


def back(request: Request, url: str, flash: str | None = None):
    if flash:
        request.session["flash"] = i18n.flash(request, flash)
    return RedirectResponse("/" if url.startswith(("//", "/\\")) else url, status_code=303)
