"""Сотрудники, назначение, статистика и кампании."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from sqlalchemy.orm import Session
from sqlalchemy import func, select

from .. import campaigns as campaigns_mod, i18n, listing, paid as paid_mod, team as team_mod
from ..models import KV, Company
from ..web import auth, back, get_db, render, saved
from .lists import _lead_filter, _new_filter

router = APIRouter()
LANDING = "https://optimus.onl/"


def _member(db: Session, uid: int):
    from ..models import User
    return db.get(User, uid)


@router.get("/about", response_class=HTMLResponse, dependencies=[Depends(auth)])
def about_page(request: Request, db: Session = Depends(get_db)):
    """О компании: услуги, шаги, цены и кейсы. Тексты лежат в базе, а не в коде: в них цены, а код открыт."""
    row = db.get(KV, "about")
    a = (row.value if row else None) or {}
    video = db.get(KV, "about:video")
    return render(request, db, "about.html", video=video.value if video else None, a=a.get(i18n.pick(request)) or a.get("ru"), landing=LANDING, tab="about")


@router.get("/about/video/{v}.mp4", dependencies=[Depends(auth)])
def about_video(v: str, db: Session = Depends(get_db)):
    """Обучающее видео. Телефон просит его кусками, поэтому из базы берём один раз, а дальше отдаём с диска."""
    import base64
    import os
    import tempfile
    from pathlib import Path
    row = db.get(KV, "about:video")
    if not row or row.value["v"] != v:
        return HTMLResponse("", status_code=404)
    path = Path(tempfile.gettempdir()) / f"about-{v}.mp4"
    if not path.exists():
        part = path.with_suffix(f".{os.getpid()}-{os.urandom(4).hex()}")
        part.write_bytes(base64.b64decode(db.get(KV, "about:video:data").value["mp4"]))
        try:
            part.replace(path)
        except PermissionError:             # Windows: файл уже положил и отдаёт соседний запрос
            part.unlink()
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=2592000"})


@router.get("/about/img/{name}.webp", dependencies=[Depends(auth)])
def about_image(name: str, db: Session = Depends(get_db)):
    """Экраны из примеров работ. Лежат в базе, имя меняется вместе с картинкой."""
    import base64
    row = db.get(KV, f"about:img:{name}"[:100])
    if not row:
        return HTMLResponse("", status_code=404)
    return Response(base64.b64decode(row.value["webp"]), media_type="image/webp", headers={"Cache-Control": "private, max-age=2592000"})


@router.get("/about/offers", response_class=HTMLResponse, dependencies=[Depends(auth)])
def offers_page(request: Request, db: Session = Depends(get_db)):
    """Коммерческие предложения. Файлы лежат в базе: в них цены и телефоны, а код открыт."""
    row = db.get(KV, "offers")
    return render(request, db, "offers.html", offers=(row.value if row else None) or [], lang=i18n.pick(request), LANG_NAMES=i18n.LANGS,
                  landing=LANDING, tab="offers")


@router.get("/about/offers/{oid}/{lang}.pdf", dependencies=[Depends(auth)])
def offer_pdf(oid: str, lang: str, save: int = 0, db: Session = Depends(get_db)):
    import base64
    row = db.get(KV, f"offer:{oid}:{lang}"[:100])
    if not row:
        return HTMLResponse("", status_code=404)
    how = "attachment" if save else "inline"
    return Response(base64.b64decode(row.value["pdf"]), media_type="application/pdf",
                    headers={"Content-Disposition": f'{how}; filename="{row.value["name"]}"', "Cache-Control": "private, no-cache"})


@router.get("/stats", response_class=HTMLResponse, dependencies=[Depends(auth)])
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


@router.get("/campaigns", response_class=HTMLResponse, dependencies=[Depends(auth)])
def campaigns_page(request: Request, c: str = "", tab: str = "search", db: Session = Depends(get_db)):
    """Как искали и как считается сила: запрос, фильтры, веса и схема. Только для суперадмина."""
    camps = campaigns_mod.all_campaigns()
    k = campaigns_mod.get(c or request.session.get("campaign")) or camps[0]
    return render(request, db, "campaigns.html", camps=camps, k=k, o=campaigns_mod.overview(db, k),
                  tab="signals" if tab == "signals" else "search", single=campaigns_mod.SINGLE_MANUAL, paid=paid_mod.status(db), ins=paid_mod.insights(db, k))


@router.get("/campaigns/scores.json", dependencies=[Depends(auth)])
def campaign_scores(c: str, db: Session = Depends(get_db)):
    """Из чего сложилась сила каждого лида: для настройки весов. Без контактов, только суперадмин."""
    from .. import local_score
    out = []
    for x in db.scalars(select(Company).where(Company.campaign == c)):
        d, b = campaigns_mod.data(x), campaigns_mod.breakdown(x)
        out.append({"n": x.name, "t": x.tier, "s": b["total"], "p": b["parts"], "l": b["lines"], "cat": d.get("google_category"), "maps": d.get("maps"),
                    "src": x.source, "dom": not x.domain.endswith(".unresolved"), "rev": local_score.size(d)[0]})
    return out


@router.get("/team", response_class=HTMLResponse, dependencies=[Depends(auth)])
def team_page(request: Request, db: Session = Depends(get_db)):
    from ..models import User
    users = db.scalars(select(User).order_by(User.active.desc(), User.name)).all()
    free = dict(db.execute(select(Company.campaign, func.count()).where(
        Company.owner_id.is_(None), Company.is_demo.is_(False), Company.status.notin_(team_mod.CLOSED))
        .group_by(Company.campaign)).all())
    return render(request, db, "team.html", users=users, stats=team_mod.stats(db, [u.id for u in users]), free=free)


def _password_error(password: str) -> str | None:
    return f"Пароль: от {team_mod.MIN_PASSWORD} до 200 символов" if not team_mod.MIN_PASSWORD <= len(password) <= 200 else None


def _login_error(db: Session, login: str, uid: int | None = None) -> str | None:
    from ..models import User
    if not team_mod.valid_login(login):
        return "Логин: латиницей, от 3 символов, без пробелов"
    taken = db.scalar(select(User.id).where(User.login == login))
    return f"Логин {login} уже занят" if taken and taken != uid else None


@router.post("/team/add", dependencies=[Depends(auth)])
def team_add(request: Request, name: str = Form(...), login: str = Form(...), password: str = Form(...),
             role: str = Form("manager"), db: Session = Depends(get_db)):
    from ..models import User
    name, login = name.strip()[:80], login.strip().lower()
    error = "Укажите имя" if not name or role not in team_mod.ROLES else _login_error(db, login) or _password_error(password)
    if error:
        return back(request, "/team", f"Не добавлено. {error}")
    u = User(name=name, login=login, role=role, active=True, session_ver=0)
    team_mod.set_password(u, password)
    db.add(u)
    db.commit()
    return back(request, "/team", f"{name}: добавлен(а), можно входить")


@router.post("/team/{uid}/access", dependencies=[Depends(auth)])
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


@router.post("/team/assign-campaign", dependencies=[Depends(auth)])
def team_assign_campaign(request: Request, campaign: str = Form(...), user: str = Form(""), scope: str = Form("free"),
                         db: Session = Depends(get_db)):
    """Целая кампания сотруднику: только свободные лиды или все, включая уже назначенных другим."""
    u = _member(db, int(user)) if user.isdigit() else None
    camp = campaigns_mod.get(campaign)
    if not u or not u.active or not camp:
        return back(request, "/team", "Выберите сотрудника и кампанию")
    where = [Company.campaign == campaign, Company.is_demo.is_(False), Company.status.notin_(team_mod.CLOSED)]
    if scope != "all":
        where.append(Company.owner_id.is_(None))
    n = team_mod.assign(db, where, u.id)
    return back(request, "/team", f"{u.name}: назначено лидов {n}, кампания «{camp['name']}»")


@router.get("/team/{uid}", response_class=HTMLResponse, dependencies=[Depends(auth)])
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


@router.post("/team/{uid}/{action}", dependencies=[Depends(auth)])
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
        n = team_mod.assign(db, [Company.owner_id == uid], to.id if to else None)
        msg = f"Передано лидов: {n}" if to else f"Снято назначение у лидов: {n}"
    else:
        return back(request, url, "Действие не выполнено")
    db.commit()
    return back(request, url, msg)


@router.post("/view-as/stop")
def view_as_stop(request: Request):
    uid = request.session.pop("view_as", None)
    return back(request, f"/team/{uid}" if uid else "/")


async def _assign_to(db: Session, ids: list[int], user: str):
    """(сколько изменилось, имя) или None, если такого сотрудника нет."""
    u = _member(db, int(user)) if user.isdigit() else None
    if user and (not u or not u.active):
        return None
    return team_mod.assign(db, [Company.id.in_(ids)], u.id if u else None) if ids else 0, u.name if u else ""


@router.post("/leads/bulk-assign", dependencies=[Depends(auth)])
async def leads_bulk_assign(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    ids = [int(x) for x in form.getlist("ids") if str(x).isdigit()]
    if form.get("pick") == "picked" and form.getlist("group"):   # очереди, отмеченные целиком, кроме снятых галочек
        extra, skip = _lead_filter(_new_filter(form, True)), {str(x) for x in form.getlist("skip")}
        for camp, _, key in (str(g).rpartition(":") for g in form.getlist("group")):
            if campaigns_mod.get(camp) and (key in listing.QUEUES or key == "all"):
                ids += db.scalars(select(Company.id).where(*listing.new_where(camp, key, extra, True)))
        ids = [x for x in dict.fromkeys(ids) if str(x) not in skip]
    if form.get("pick") == "all":                   # весь список «Новых», а не только показанные строки
        where = [*listing.new(True), *_lead_filter(_new_filter(form, True)), Company.campaign.in_([c["id"] for c in campaigns_mod.all_campaigns()])]
        if form.get("campaign"):
            where.append(listing.in_campaign(str(form["campaign"])))
        ids = list(db.scalars(select(Company.id).where(*where)))
    if form.get("user") == "-" or not ids:
        return back(request, request.headers.get("referer") or "/leads", "Отметьте лидов и выберите сотрудника")
    res = await _assign_to(db, ids, str(form.get("user") or ""))
    return back(request, request.headers.get("referer") or "/leads", "Сотрудник не найден" if res is None else
                f"{res[1]}: назначено лидов {res[0]}" if res[1] else f"Снято назначение у лидов: {res[0]}")


@router.post("/leads/{cid}/assign", dependencies=[Depends(auth)])
async def lead_assign(request: Request, cid: int, user: str = Form(""), next: str = Form("/"), db: Session = Depends(get_db)):
    res = await _assign_to(db, [cid], user)
    if (r := saved(request, res is not None)):
        return r
    return back(request, next if next.startswith("/") else "/", "Сотрудник не найден" if res is None else
                f"Лид назначен: {res[1]}" if res[1] else "Назначение снято")
