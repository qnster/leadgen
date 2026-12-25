"""Копия базы: страница суперадмина и адреса для компьютера, который её забирает."""
from fastapi import APIRouter, Depends, Form, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from .. import backup
from ..web import auth, back, get_db, render

router = APIRouter()


@router.get("/backup", response_class=HTMLResponse, dependencies=[Depends(auth)])
def backup_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "backup.html", b=backup.view(db))


@router.post("/backup/key", dependencies=[Depends(auth)])
def backup_key(db: Session = Depends(get_db)):
    return Response(backup.new_key(db), media_type="application/octet-stream",
                    headers={"content-disposition": 'attachment; filename="leadgen-backup.key"', "cache-control": "no-store"})


@router.post("/backup/off", dependencies=[Depends(auth)])
def backup_off(request: Request, db: Session = Depends(get_db)):
    backup.turn_off(db)
    return back(request, "/backup", "Копии выключены, ключ больше не действует")


@router.get("/api/backup")
def backup_get(after: int | None = None, x_backup_key: str = Header(""), db: Session = Depends(get_db)):
    if not backup.allowed(db, x_backup_key):
        return JSONResponse({"ok": False}, status_code=403)
    return StreamingResponse(backup.dump(after), media_type="application/gzip", headers={"cache-control": "no-store"})


@router.post("/api/backup/done")
def backup_done(size: int = Form(0), x_backup_key: str = Header(""), db: Session = Depends(get_db)):
    if not backup.allowed(db, x_backup_key):
        return JSONResponse({"ok": False}, status_code=403)
    backup.done(db, size)
    return {"ok": True}
