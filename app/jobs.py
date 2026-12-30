"""Что сервер делает сам: при запуске и по расписанию."""
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI
from sqlalchemy import func, select

from . import campaigns as campaigns_mod, pipeline
from .config import settings
from .db import init_db, SessionLocal
from .utils import utcnow


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _load_sender()
    if settings.desktop:                              # свои задачи делает сервер, компьютер только обменивается с ним
        import asyncio
        from . import desktop
        task = asyncio.create_task(desktop.loop())
        yield
        task.cancel()
        return
    _close_interrupted_runs()
    with SessionLocal() as db:
        state = campaigns_mod.score_state(db)
        if state == "rules":                          # новые правила: списки сразу должны быть верными
            campaigns_mod.rescore(db)
    if state == "day":
        _rescore_later()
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


def _rescore_later() -> None:
    """Ежедневный пересчёт силы — в фоне, чтобы сервер отвечал сразу."""
    import threading

    def work():
        with SessionLocal() as db:
            campaigns_mod.rescore(db)
    threading.Thread(target=work, daemon=True).start()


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
    """Есть лиды без свежих проверок, и последний раз запускали не меньше 2 часов назад."""
    from . import checks
    from .models import RunLog
    with SessionLocal() as db:
        last = db.scalar(select(RunLog).where(RunLog.kind == "check_leads").order_by(RunLog.id.desc()).limit(1))
        wait = timedelta(minutes=20) if last is not None and last.status == "error" else timedelta(hours=2)   # прерванное продолжаем
        return (last is None or last.started_at < utcnow() - wait) and checks.anything_due(db)


def _voice_due() -> bool:
    """Ночь в Турции, есть записи без текста или перевода, и последний раз пробовали не меньше 50 минут назад."""
    from . import speech
    from .models import RunLog
    if not (settings.groq_key and speech.is_night()):
        return False
    with SessionLocal() as db:
        last = db.scalar(select(func.max(RunLog.started_at)).where(RunLog.kind == "night_voice"))
        return (last is None or last < utcnow() - timedelta(minutes=50)) and bool(speech.pending(db))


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
