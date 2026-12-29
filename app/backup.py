"""Копия базы: сжатый поток строк JSON. Забирает её компьютер владельца (scripts/backup_pc.py), возвращает scripts/restore_backup.py.

Голосовые части тяжёлые и не меняются, поэтому идут отдельно и только новые: иначе ежедневная копия съест бесплатный трафик."""
import base64
import hashlib
import json
import secrets
import zlib
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import engine
from .models import KV, Base
from .utils import utcnow

KEY = "backup"
AUDIO = "note_audio_part"
LATE = timedelta(days=3)


def _plain(v):
    if isinstance(v, (bytes, memoryview)):
        return {"$b": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, datetime):
        return {"$t": v.isoformat()}
    if isinstance(v, date):
        return {"$d": v.isoformat()}
    return v


def _lines(after: int | None):
    """after=None — всё, кроме голосовых частей; число — голосовые части новее этого номера. В конце строка с количеством."""
    count = {}
    with engine.connect() as conn:
        if engine.dialect.name == "postgresql":              # вся копия — на один момент времени
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
        for t in Base.metadata.sorted_tables:
            if t.name in ("sync_rows", "sync_ops") or (t.name == AUDIO) != (after is not None):
                continue
            q = select(t).order_by(*t.primary_key.columns)
            if after is not None:
                q = q.where(t.c.id > after)
            count[t.name] = 0
            for row in conn.execution_options(stream_results=True, yield_per=5 if t.name in (AUDIO, "shots", "note_audio") else 100).execute(q).mappings():
                count[t.name] += 1
                yield json.dumps({"t": t.name, "r": {k: _plain(v) for k, v in row.items()}}, ensure_ascii=False, separators=(",", ":"))
    yield json.dumps({"end": count})


def dump(after: int | None = None):
    z = zlib.compressobj(5, zlib.DEFLATED, 31)               # 31 — формат .gz
    for line in _lines(after):
        part = z.compress(line.encode() + b"\n")
        if part:
            yield part
    yield z.flush()


def state(db: Session) -> dict:
    row = db.get(KV, KEY)
    return (row.value if row else None) or {}


def _save(db: Session, value: dict) -> None:
    db.merge(KV(key=KEY, value=value))
    db.commit()


def new_key(db: Session) -> str:
    """Ключ видит только тот, кто его скачал: в базе лежит отпечаток. Новый ключ отменяет прежний."""
    key = secrets.token_urlsafe(32)
    _save(db, {**state(db), "hash": hashlib.sha256(key.encode()).hexdigest(), "since": utcnow().isoformat()})
    return key


def turn_off(db: Session) -> None:
    _save(db, {k: v for k, v in state(db).items() if k not in ("hash", "since")})


def allowed(db: Session, key: str) -> bool:
    want = state(db).get("hash")
    return bool(want and key) and secrets.compare_digest(hashlib.sha256(key.encode()).hexdigest(), want)


def done(db: Session, size: int) -> None:
    _save(db, {**state(db), "last": utcnow().isoformat(), "bytes": size})


def view(db: Session) -> dict:
    s = state(db)
    last = datetime.fromisoformat(s["last"]) if s.get("last") else None
    since = datetime.fromisoformat(s["since"]) if s.get("since") else None
    return {"on": bool(s.get("hash")), "last": last, "mb": round((s.get("bytes") or 0) / 1048576, 1),
            "late": bool(since) and max(filter(None, (last, since))) < utcnow() - LATE}
