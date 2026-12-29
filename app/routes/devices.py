"""Подключение программы на компьютере и обмен данными с ней. Сам обмен — в app/sync.py."""
import os
import re
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import sync
from ..web import auth, back, get_db, render

router = APIRouter()
HASH = r"[0-9a-f]{64}"


@router.get("/devices", response_class=HTMLResponse, dependencies=[Depends(auth)])
def devices_page(request: Request, h: str = "", n: str = "", db: Session = Depends(get_db)):
    have = sync.devices(db)
    new = {"hash": h, "name": re.sub(r"[^\w .-]", "", n)[:40] or "Компьютер", "code": h[:6].upper()} if re.fullmatch(HASH, h) and h not in have else None
    rows = [{"hash": k, "name": d["name"], "since": datetime.fromisoformat(d["since"])} for k, d in have.items()]
    return render(request, db, "devices.html", new=new, rows=rows, linked=h in have)


@router.post("/devices/link", dependencies=[Depends(auth)])
def devices_link(request: Request, h: str = Form(...), n: str = Form(""), db: Session = Depends(get_db)):
    if not re.fullmatch(HASH, h) or request.scope.get("device"):
        return back(request, "/devices", "Компьютер не подключён")
    sync.link(db, h, n.strip() or "Компьютер", request.state.real.id)
    return back(request, f"/devices?h={h}")


@router.post("/devices/unlink", dependencies=[Depends(auth)])
def devices_unlink(request: Request, h: str = Form(...), db: Session = Depends(get_db)):
    sync.unlink(db, h)
    return back(request, "/devices", "Компьютер отключён")


@router.post("/api/sync")
async def api_sync(request: Request):
    """Изменения после отметки since. Доступ проверяет DeviceAccess по ключу компьютера."""
    if not request.scope.get("device"):
        return JSONResponse({"device": False}, status_code=403)
    if not await run_in_threadpool(sync.ready):
        return JSONResponse({"device": True}, status_code=503)
    ask = await request.json()
    since = ask.get("since") if isinstance(ask.get("since"), int) else None
    refresh = [x for x in ask.get("refresh") or [] if isinstance(x, list) and len(x) == 2][:20000]
    return StreamingResponse(sync.stream(since, str(ask.get("epoch") or ""), refresh), media_type="application/gzip",
                             headers={"cache-control": "no-store", "x-uid": str(request.scope["device"].id),
                                      "x-commit": os.getenv("RENDER_GIT_COMMIT", "")})
