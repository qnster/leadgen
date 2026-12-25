"""Заметки, голос и расшифровка."""
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, select

from .. import team as team_mod
from ..db import SessionLocal
from ..utils import utcnow
from ..web import auth, get_db

router = APIRouter()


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
    from ..models import LeadNote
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


@router.post("/notes/audio", dependencies=[Depends(auth)])
def note_audio_part(request: Request, uid: str = Form(...), me: int = Form(...), lead: int = Form(...), at: float = Form(...),
                    start: int = Form(...), count: int = Form(...), secs: int = Form(0), mime: str = Form(""), kind: str = Form(""),
                    audio: UploadFile = File(...), db: Session = Depends(get_db)):
    """Очередная часть голосовой записи. Отвечаем, сколько кусочков уже есть: телефон продолжит с этого места."""
    from sqlalchemy.exc import IntegrityError
    from ..db import db_full
    from ..models import LeadNote, NoteAudioPart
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


@router.post("/notes/sync", dependencies=[Depends(auth)])
def note_sync(request: Request, uid: str = Form(...), me: int = Form(...), lead: int = Form(...), at: float = Form(...),
              text: str = Form(""), hidden: str = Form(""), secs: int = Form(0), state: str = Form(""),
              audio: UploadFile | None = File(None), db: Session = Depends(get_db)):
    """Заметка с телефона, в том числе записанная без сети. Можно прислать повторно: вторая не появится."""
    from ..models import LeadNote, NoteAudio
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


@router.post("/notes/{nid}/hide", dependencies=[Depends(auth)])
def note_hide(request: Request, nid: int, me: int = Form(...), db: Session = Depends(get_db)):
    """Сотрудник удалил заметку у себя. На сервере она остаётся, её видит суперадмин."""
    from ..models import LeadNote
    if me != request.state.real.id:
        return JSONResponse({"ok": False}, status_code=409)
    n = db.get(LeadNote, nid)
    if not n or n.user_id != me:
        return JSONResponse({"ok": False}, status_code=403)
    n.hidden_at = n.hidden_at or utcnow()
    db.commit()
    return {"ok": True}


@router.get("/notes/{nid}/audio", dependencies=[Depends(auth)])
def note_audio(nid: int, db: Session = Depends(get_db)):
    """Запись целиком. Читаем из базы по одной части, чтобы три часа голоса не заняли память сервера."""
    from fastapi.responses import Response, StreamingResponse
    from ..models import LeadNote, NoteAudio, NoteAudioPart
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


@router.get("/notes/{nid}/text", dependencies=[Depends(auth)])
def note_text(nid: int, db: Session = Depends(get_db)):
    from .. import speech
    from ..models import LeadNote, NoteText
    n = db.get(LeadNote, nid)
    return speech.view(n, db.get(NoteText, nid)) if n else JSONResponse({"ok": False}, status_code=404)


@router.post("/notes/{nid}/text", dependencies=[Depends(auth)])
def note_text_step(nid: int, lang: str = Form(""), db: Session = Depends(get_db)):
    """Один шаг: распознать следующие 5 минут или перевести следующий кусок. Телефон повторяет, пока не готово."""
    from .. import speech
    from ..models import LeadNote, NoteText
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
