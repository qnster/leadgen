"""Вкладка «Email рассылка». Только для суперадмина: в MANAGER_ROUTES этих адресов нет."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import mailing
from ..models import MailTo
from ..web import auth, back, get_db, render

router = APIRouter(prefix="/mailing", dependencies=[Depends(auth)])
HOME = "/mailing"


@router.get("", response_class=HTMLResponse)
def page(request: Request, db: Session = Depends(get_db)):
    s = mailing.state(db)
    rows = db.scalars(select(MailTo).order_by(MailTo.id.desc()).limit(300)).all()
    return render(request, db, "mailing.html", s=s, rows=rows, n=mailing.counts(db), today=mailing.sent_today(db),
                  STATUS=mailing.STATUS, MAX_DAY=mailing.MAX_DAY, script=mailing.script(db))


@router.post("/add")
def add(request: Request, emails: str = Form(""), db: Session = Depends(get_db)):
    new, skipped = mailing.add(db, emails)
    if not new and not skipped:
        return back(request, HOME, "Адресов не нашли")
    return back(request, HOME, f"Добавлено: {new}. Пропущено: {skipped}")


@router.post("/letter")
def letter(request: Request, subject: str = Form(""), text: str = Form(""), name: str = Form(""), per_day: int = Form(10),
           todo: str = Form("save"), db: Session = Depends(get_db)):
    s = mailing.save(db, subject=" ".join(subject.split())[:200], text=text.replace("\r\n", "\n").strip()[:10000],
                     name=" ".join(name.split())[:80] or "Optimus", per_day=max(1, min(per_day, mailing.MAX_DAY)))
    if todo == "save":
        return back(request, HOME, "Сохранено")
    if not (s["subject"] and s["text"]):
        return back(request, HOME, "Напишите тему и текст письма")
    if not s["url"]:
        return back(request, HOME, "Сначала подключите почту")
    if todo == "test":
        try:
            mailing._post(s, **mailing.letter(s, s["from"]))
        except mailing.MailError as e:
            return back(request, HOME, str(e))
        return back(request, HOME, "Пробное письмо отправлено вам")
    if not mailing.counts(db).get("wait"):
        return back(request, HOME, "Добавьте адреса")
    mailing.save(db, on=True, error="")
    mailing.tick_later()
    return back(request, HOME, "Рассылка запущена")


@router.post("/pause")
def pause(request: Request, db: Session = Depends(get_db)):
    mailing.save(db, on=False)
    return back(request, HOME, "Рассылка на паузе")


@router.post("/connect")
def connect(request: Request, url: str = Form(""), db: Session = Depends(get_db)):
    try:
        mailing.connect(db, url)
    except mailing.MailError as e:
        return back(request, HOME, str(e))
    return back(request, HOME, "Почта подключена")


@router.post("/{mid}/delete")
def delete(request: Request, mid: int, db: Session = Depends(get_db)):
    row = db.get(MailTo, mid)
    if row and row.status in ("wait", "error"):
        db.delete(row)
        db.commit()
    return back(request, HOME)
