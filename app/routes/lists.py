"""Списки лидов: «Новые», «В работе» и их подгрузка."""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import and_, case, or_, select, true

from .. import backup, campaigns as campaigns_mod, listing, metrics as metrics_mod, niches as niches_mod
from ..models import Company, Event, STATUS_LABELS
from ..web import _pick_campaign, auth, back, fragment, get_db, render

router = APIRouter()


NEW_FILTERS = ("q", "sort", "owner", "wrote", "claims")


def _new_filter(values, admin: bool) -> dict:
    f = {k: str(values.get(k) or "") for k in NEW_FILTERS}
    return f if admin else {**f, "owner": ""}


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(auth)])
def dashboard(request: Request, db: Session = Depends(get_db)):
    """«Новые»: задачи на сегодня. Лид уходит отсюда, как только ему сменили статус."""
    p = request.query_params
    if p.get("stage") and p["stage"] != "linkedin_task":
        return RedirectResponse(f"/leads?{p}", status_code=303)
    cur, admin = _pick_campaign(request), request.state.user.role == "superadmin"
    f = _new_filter(p, admin)
    data = listing.fresh(db, cur, _lead_filter(f), f, request.state.real.id, admin)
    switch = campaigns_mod.switcher(db, *listing.new(admin))
    return render(request, db, "tasks.html", cur=cur, **data, f={**f, "stage": "linkedin_task"}, sorts=NEW_SORTS, view="new",
                  switch=switch, new_n=sum(x["n"] for x in switch),
                  backup_late=admin and backup.view(db)["late"])


@router.get("/api/metrics", dependencies=[Depends(auth)])
def api_metrics(days: int = 30, db: Session = Depends(get_db)):
    return JSONResponse(metrics_mod.compute(db, max(1, min(days, 365))))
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
    from ..models import LeadNote
    mine = select(LeadNote.company_id).where(LeadNote.hidden_at.is_(None))
    if f.get("wrote"):                                       # писал или диктовал человек
        out.append(Company.id.in_(mine.where(LeadNote.source.is_(None))))
    if f.get("claims"):                                      # жалобы, которые добавила программа
        out.append(Company.id.in_(mine.where(LeadNote.source.isnot(None))))
    return out


def _work_query(request: Request, db: Session, due: dict) -> tuple[list, list, dict, bool]:
    """«В работе»: условия, порядок, значения фильтров и искали ли что-то. Всё, кроме новых и архива: архив виден только по статусу."""
    p = request.query_params
    f = {k: p.get(k, "") for k in ("stage", "country", "signal", "q", "wrote", "claims", "sort", "analyzed", "niche", "owner", "tag", "due", "demo")}
    f["sort"] = f["sort"] or "recent"
    statuses, manager = [s for s in p.getlist("status") if s], request.state.user.role == "manager"
    where = [] if f["demo"] else [Company.is_demo.is_(False)]
    if f["stage"] in campaigns_mod.STAGES:
        done = Company.status.in_(campaigns_mod.STAGES[f["stage"]][1])
        if f["stage"] == "linkedin_task":                     # новые без менеджера лежат на вкладке «Новые»
            done = and_(done, Company.owner_id.isnot(None))
    elif f["stage"] == "all" or statuses:
        done = Company.status.notin_(campaigns_mod.NOT_STARTED) if manager else true()
    else:
        done = Company.status.notin_([*campaigns_mod.NOT_STARTED, *campaigns_mod.ARCHIVE])
        if not manager:                                       # назначенные видны здесь при любом статусе, кроме архива
            done = or_(done, and_(Company.status.in_(campaigns_mod.NOT_STARTED), Company.owner_id.isnot(None)))
    where += [done, *_lead_filter(f)]
    if statuses:
        where.append(Company.status.in_(statuses))
    if f["due"]:
        where.append(Company.id.in_(list(due)))
    if f["analyzed"] in ("yes", "no"):
        where.append(Company.fit.isnot(None) if f["analyzed"] == "yes" else Company.fit.is_(None))
    if f["country"]:
        where.append(Company.country == f["country"].upper())
    if f["signal"]:
        where.append(Company.primary_signal == f["signal"])
    if f["niche"]:
        where.append(Company.niche == f["niche"])
    if f["tag"]:
        where.append(Company.tags.ilike(f"%{f['tag']}%"))
    quality = case({"A": 0, "B": 1, "C": 2}, value=Company.tier, else_=3)
    order = {
        "quality": [quality, Company.fit.is_(None), Company.score.desc().nullslast()],
        "score": [Company.score.desc().nullslast()],
        "recent": [*([case((Company.id.in_(list(due)), 0), else_=1)] if due else []), Company.updated_at.desc()],
        "new": [Company.created_at.desc()],
        "old": [Company.created_at],
        "name": [Company.name],
        "country": [Company.country.nullslast(), quality],
        "status": [Company.status, quality],
    }.get(f["sort"], [quality])
    found = any(f[k] for k in ("q", "owner", "wrote", "claims", "stage", "due"))
    return where, order, {**f, "status": statuses, "done": done}, found


@router.get("/leads", response_class=HTMLResponse, dependencies=[Depends(auth)])
def leads(request: Request, db: Session = Depends(get_db)):
    admin = request.state.user.role == "superadmin"
    if request.query_params.get("stage") == "linkedin_task" and not admin:
        return RedirectResponse(f"/?{request.query_params}", status_code=303)
    due = campaigns_mod.followups(db)
    where, order, f, found = _work_query(request, db, due)
    done, cur = f.pop("done"), _pick_campaign(request)
    src = {k: v for k, v in request.query_params.items() if k not in ("campaign", "status")}
    data = listing.work(db, [*where, *([listing.in_campaign(cur)] if cur else [])], order,
                        {**src, **({"status": f["status"]} if f["status"] else {})}, found, request.state.real.id, admin)
    countries = sorted(x for x in db.scalars(select(Company.country).distinct()) if x) if admin else []
    return render(request, db, "leads.html", **data, cur=cur, switch=campaigns_mod.switcher(db, done), countries=countries, sorts=LEAD_SORTS,
                  view="work", found=found, due=due, f={**f, "campaign": cur})


@router.get("/leads/rows", response_class=HTMLResponse, dependencies=[Depends(auth)])
def lead_rows(request: Request, view: str = "new", camp: str = "", queue: str = "all", offset: int = 0, db: Session = Depends(get_db)):
    """Следующая порция строк списка: те же условия, что у страницы."""
    admin, me = request.state.user.role == "superadmin", request.state.real.id
    offset, due = max(0, offset), {}
    if view == "work":
        due = campaigns_mod.followups(db)
        where, order, _f, _found = _work_query(request, db, due)
        where.append(listing.in_campaign(camp))
    else:
        f = _new_filter(request.query_params, admin)
        where, order = listing.new_where(camp, queue, _lead_filter(f), admin), listing.new_order(f["sort"])
    rows = listing.light(db, where, order, offset, me, admin, listing.PAGE + 1)       # на одну больше: есть ли ещё
    src = {**{k: v for k, v in request.query_params.items() if k not in ("offset", "status")}, "status": request.query_params.getlist("status")}
    part = {"rows": rows[:listing.PAGE], "more": listing.url(src, offset + listing.PAGE) if len(rows) > listing.PAGE else ""}
    return fragment(request, db, "_rows.html", part=part, view=view, page="/leads" if view == "work" else "/", flags=due)


@router.get("/leads/{cid}/card", response_class=HTMLResponse, dependencies=[Depends(auth)])
def lead_card(request: Request, cid: int, db: Session = Depends(get_db)):
    """Содержимое одной карточки: меню, заметки, контакты и текст."""
    c = db.get(Company, cid)
    if not c or not campaigns_mod.get(c.campaign):
        return HTMLResponse("", status_code=404)
    return fragment(request, db, "_card.html", x=campaigns_mod.card(c))


@router.post("/leads/bulk-status", dependencies=[Depends(auth)])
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


@router.get("/pipeline", response_class=HTMLResponse, dependencies=[Depends(auth)])
def pipeline_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "pipeline.html", cols=metrics_mod.pipeline_board(db))


@router.get("/leads.csv", dependencies=[Depends(auth)])
def leads_csv(request: Request, db: Session = Depends(get_db)):
    import csv
    import io

    from fastapi.responses import Response
    from ..people import best as best_person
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


@router.get("/awaiting", response_class=HTMLResponse, dependencies=[Depends(auth)])
def awaiting_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "awaiting.html", tasks=metrics_mod.awaiting(db))


@router.get("/sent", response_class=HTMLResponse, dependencies=[Depends(auth)])
def sent_page(request: Request, tag: str = "", status: str = "", db: Session = Depends(get_db)):
    rows = metrics_mod.sent_leads(db, tag, status)
    tags = sorted({t for r in rows for t in r["c"].tag_list})
    return render(request, db, "sent.html", rows=rows, tags=tags, f={"tag": tag, "status": status})
