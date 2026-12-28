"""Служебные адреса с ключом: расписание и загрузка данных."""
import secrets

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, select

from .. import campaigns as campaigns_mod, channels as channels_mod, mailing, metrics as metrics_mod, pipeline
from ..config import settings
from ..db import SessionLocal
from ..jobs import _checks_due, _load_sender, _rescore_later, _voice_due
from ..models import Company
from ..web import get_db

router = APIRouter()


@router.api_route("/cron/{kind}", methods=["GET", "POST"])
def cron(kind: str, token: str = ""):
    """Внешнее расписание (cron-job.org) будит приложение и запускает задачу в фоне."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    if kind not in pipeline.RUN_KINDS:
        return JSONResponse({"ok": False, "error": "unknown kind"}, status_code=404)
    mailing.tick_later()                                       # своя пауза на вкладке «Email рассылка»
    with SessionLocal() as db:
        if campaigns_mod.score_state(db):
            _rescore_later()
    if _voice_due() and pipeline.run_async("night_voice"):     # бесплатный лимит Groq, пауза его не касается
        return {"ok": True, "started": True, "kind": "night_voice"}
    if _checks_due() and pipeline.run_async("check_leads"):    # бесплатно, поэтому работает и на паузе
        return {"ok": True, "started": True, "kind": "check_leads"}
    if pipeline.is_paused():
        return {"ok": True, "started": False, "paused": True}
    return {"ok": True, "started": pipeline.run_async(kind)}


@router.get("/api/top-leads")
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


@router.get("/api/lead-state")
def api_lead_state(token: str = "", q: str = "", db: Session = Depends(get_db)):
    """Где лид и почему его нет в задачах: статус, качество, контакт ЛПРа. q — часть названия или домена."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    if len(q.strip()) < 3:
        return JSONResponse({"ok": False, "error": "q: минимум 3 символа"}, status_code=400)
    like = f"%{q.strip().lower()}%"
    rows = db.scalars(select(Company).where(or_(func.lower(Company.name).like(like), Company.domain.like(like)))
                      .limit(10)).all()
    from ..people import people_of
    return {"ok": True, "leads": [{
        "id": c.id, "name": c.name, "domain": c.domain, "status": c.status, "tier": c.tier,
        "score": round(c.score or 0), "tags": c.tag_list,
        "people": [p["name"] for p in people_of(c)][:5],
        "dm": [{"kind": ch["kind"], "handle": ch["handle"], "employee": bool(ch.get("employee"))}
               for ch in channels_mod.available(c) if ch["kind"] in channels_mod.DM_SOCIAL],
        "has_dm": channels_mod.has_dm(channels_mod.available(c))} for c in rows]}


@router.get("/api/runs")
def api_runs(token: str = "", kind: str = "", limit: int = 5, db: Session = Depends(get_db)):
    """Последние запуски с журналом — проверить фоновую задачу на сервере без входа в админку."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    from ..models import RunLog
    q = select(RunLog).order_by(RunLog.id.desc()).limit(min(limit, 20))
    if kind:
        q = q.where(RunLog.kind == kind)
    return {"ok": True, "runs": [{
        "id": r.id, "kind": r.kind, "status": r.status, "stats": r.stats,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "log_tail": (r.log or "")[-3000:]} for r in db.scalars(q)]}


@router.post("/api/sender")
def api_sender(name: str, title: str = "", token: str = "", db: Session = Depends(get_db)):
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    from ..models import KV
    value = {"name": name.strip(), "title": title.strip() or settings.sender_title}
    row = db.get(KV, "sender")
    if row is None:
        db.add(KV(key="sender", value=value))
    else:
        row.value = value
    db.commit()
    _load_sender()
    return JSONResponse({"ok": True, "sender": value, "rewrite_started": pipeline.run_async("rewrite")})


@router.post("/api/import-leads")
async def cron_import(request: Request, token: str = "", db: Session = Depends(get_db)):
    """Перенос уже проанализированных лидов (с компьютера на сервер). Защищён CRON_TOKEN."""
    if not settings.cron_token or not secrets.compare_digest(token, settings.cron_token):
        return JSONResponse({"ok": False}, status_code=403)
    from ..transfer import import_companies
    return JSONResponse({"ok": True, **import_companies(db, await request.json())})
